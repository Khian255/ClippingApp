#!/usr/bin/env python3
"""
Post App - link your YouTube account once, then post a video with your own title and caption.

Security:
  * You sign in on Google's own page in your browser. This app never sees your password.
  * It asks Google for ONE permission only: upload videos (plus your email, to show who is linked).
  * The login token is kept in Windows Credential Manager (via the OS keyring), not in a plain file.
  * If your computer has no secure storage, the app refuses to save a login.
  * Nothing is uploaded until you read the summary and press Yes.

Setup:  pip install google-api-python-client google-auth-oauthlib keyring
Run:    python post_app.py
"""
import base64
import json
import os
import queue
import threading
import urllib.parse
import urllib.request
import webbrowser

SERVICE = "ClipPostApp"
ACCOUNT = "youtube"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "openid",
          "https://www.googleapis.com/auth/userinfo.email"]
TOKEN_URI = "https://oauth2.googleapis.com/token"
SECURE_BACKENDS = ("WinVault", "Windows", "macOS", "SecretService", "KWallet", "kwallet")


# ---------- secure storage ----------
def secure_keyring():
    """Return the keyring module, but only if it is a real secure store."""
    try:
        import keyring
    except ImportError:
        raise RuntimeError("Needs the keyring package. Run:  pip install keyring")
    kr = keyring.get_keyring()
    names = [type(b).__module__ + "." + type(b).__name__ for b in getattr(kr, "backends", [kr])] or []
    names.append(type(kr).__module__ + "." + type(kr).__name__)
    if not any(any(ok in n for ok in SECURE_BACKENDS) for n in names):
        raise RuntimeError("No secure password storage was found on this computer, so I will not save your login.")
    return keyring


def save_login(data):
    secure_keyring().set_password(SERVICE, ACCOUNT, json.dumps(data))


def load_login():
    try:
        raw = secure_keyring().get_password(SERVICE, ACCOUNT)
    except RuntimeError:
        return None
    return json.loads(raw) if raw else None


def delete_login():
    kr = secure_keyring()
    try:
        kr.delete_password(SERVICE, ACCOUNT)
    except Exception:
        pass


def jwt_email(id_token):
    """Read the email out of Google's ID token (for display only)."""
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("email", "")
    except Exception:
        return ""


# ---------- account linking ----------
def link_youtube(client_secret_path):
    """Opens the browser for Google sign-in. Returns the linked email."""
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        raise RuntimeError("Needs google-auth-oauthlib. Run:  pip install google-api-python-client google-auth-oauthlib keyring")
    secure_keyring()  # fail early, before opening the browser, if we could not store the login
    with open(client_secret_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    inst = cfg.get("installed") or cfg.get("web") or {}
    if not inst.get("client_id") or not inst.get("client_secret"):
        raise RuntimeError("That file is not a Google OAuth client file. Download the JSON for a 'Desktop app' client.")
    flow = InstalledAppFlow.from_client_secrets_file(client_secret_path, SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent",
                                  authorization_prompt_message="", success_message="Linked! You can close this tab and go back to Post App.")
    if not creds.refresh_token:
        raise RuntimeError("Google did not give a long-lived login. Remove this app at myaccount.google.com/permissions and try again.")
    email = jwt_email(getattr(creds, "id_token", "") or "")
    # only the small pieces we need are stored; the short-lived access token is never saved
    save_login({"refresh_token": creds.refresh_token, "client_id": inst["client_id"],
                "client_secret": inst["client_secret"], "email": email})
    return email


def unlink_youtube(log):
    data = load_login()
    if data:
        try:
            req = urllib.request.Request("https://oauth2.googleapis.com/revoke",
                                         data=urllib.parse.urlencode({"token": data["refresh_token"]}).encode(),
                                         headers={"Content-Type": "application/x-www-form-urlencoded"})
            urllib.request.urlopen(req, timeout=15)
            log("Access revoked at Google.")
        except Exception:
            log("Could not reach Google to revoke access. You can also remove it at myaccount.google.com/permissions.")
    delete_login()


# ---------- posting ----------
def clean_text(s):
    return s.replace("<", "").replace(">", "").strip()


def build_body(title, caption, shorts, privacy, synthetic, paid):
    title = clean_text(title)[:100]
    desc = clean_text(caption)
    if shorts and "#shorts" not in desc.lower():
        desc = (desc + "\n\n#Shorts").strip()
    desc = desc.encode("utf-8")[:4900].decode("utf-8", "ignore")
    return {
        "snippet": {"title": title, "description": desc, "categoryId": "20"},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False,
                   "containsSyntheticMedia": bool(synthetic)},
        "paidProductPlacementDetails": {"hasPaidProductPlacement": bool(paid)},
    }


def run_upload(yt, path, body, progress):
    """Resumable upload through an already-built YouTube service. Returns the video id."""
    from googleapiclient.http import MediaFileUpload
    from googleapiclient.errors import HttpError

    def attempt(b, part):
        media = MediaFileUpload(path, chunksize=8 * 1024 * 1024, resumable=True, mimetype="video/*")
        req = yt.videos().insert(part=part, body=b, media_body=media)
        resp = None
        while resp is None:
            status, resp = req.next_chunk()
            if status:
                progress(int(status.progress() * 100))
        return resp["id"]

    try:
        return attempt(body, "snippet,status,paidProductPlacementDetails")
    except HttpError as e:
        if getattr(e.resp, "status", 0) == 400 and "paidProduct" in str(e):
            b = {k: v for k, v in body.items() if k != "paidProductPlacementDetails"}
            return attempt(b, "snippet,status")
        raise


def post_to_youtube(path, body, progress):
    data = load_login()
    if not data:
        raise RuntimeError("No account is linked. Press 'Link YouTube' first.")
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    creds = Credentials(None, refresh_token=data["refresh_token"], token_uri=TOKEN_URI,
                        client_id=data["client_id"], client_secret=data["client_secret"], scopes=SCOPES)
    creds.refresh(Request())
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    return run_upload(yt, path, body, progress)


def explain_error(e):
    s = str(e)
    if "quotaExceeded" in s or "uploadLimitExceeded" in s:
        return "YouTube says you have hit a daily upload limit. Try again tomorrow."
    if "invalid_grant" in s:
        return "Your login expired or was removed. Press Unlink, then Link YouTube again."
    if "forbidden" in s.lower() or "403" in s:
        return "YouTube refused the upload. Check that the YouTube Data API is enabled for your project. Details: " + s[:200]
    return s[:300]


# ---------- GUI ----------
def main():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    root = tk.Tk()
    root.title("Post App")
    root.geometry("700x860")
    q = queue.Queue()
    state = {"video": None}

    def pump():
        try:
            while True:
                m = q.get_nowait()
                if callable(m):
                    m()
                else:
                    box.configure(state="normal")
                    box.insert("end", m + "\n")
                    box.see("end")
                    box.configure(state="disabled")
        except queue.Empty:
            pass
        root.after(150, pump)

    pad = {"padx": 10, "pady": 4}
    f = ttk.Frame(root)
    f.pack(fill="both", expand=True, padx=8, pady=8)

    # 1. account
    ttk.Label(f, text="1. Your account", font=("", 11, "bold")).pack(anchor="w", **pad)
    arow = ttk.Frame(f)
    arow.pack(fill="x", **pad)
    acct_lbl = ttk.Label(arow, text="YouTube: not linked")
    acct_lbl.pack(side="left")
    unlink_btn = ttk.Button(arow, text="Unlink")
    unlink_btn.pack(side="right")
    link_btn = ttk.Button(arow, text="Link YouTube...")
    link_btn.pack(side="right", padx=6)
    help_btn = ttk.Button(arow, text="How do I set this up?")
    help_btn.pack(side="right")

    def refresh_account():
        try:
            d = load_login()
        except Exception:
            d = None
        acct_lbl.configure(text=("YouTube: linked as " + (d.get("email") or "your Google account")) if d else "YouTube: not linked")
        link_btn.configure(state="disabled" if d else "normal")
        unlink_btn.configure(state="normal" if d else "disabled")
        update_post_state()

    # 2. video
    ttk.Label(f, text="2. Choose the video", font=("", 11, "bold")).pack(anchor="w", **pad)
    vrow = ttk.Frame(f)
    vrow.pack(fill="x", **pad)
    vid_var = tk.StringVar()
    ttk.Entry(vrow, textvariable=vid_var, state="readonly").pack(side="left", fill="x", expand=True)

    def browse():
        p = filedialog.askopenfilename(title="Choose a video",
                                       filetypes=[("Video", "*.mp4 *.mov *.mkv *.webm *.avi *.m4v"), ("All files", "*.*")])
        if p:
            state["video"] = p
            vid_var.set(p)
            if not title_var.get().strip():
                title_var.set(os.path.splitext(os.path.basename(p))[0][:100])
            update_post_state()
    ttk.Button(vrow, text="Browse...", command=browse).pack(side="left", padx=6)

    # 3. caption
    ttk.Label(f, text="3. Write your title and caption", font=("", 11, "bold")).pack(anchor="w", **pad)
    trow = ttk.Frame(f)
    trow.pack(fill="x", **pad)
    ttk.Label(trow, text="Title").pack(side="left")
    title_var = tk.StringVar()
    ttk.Entry(trow, textvariable=title_var).pack(side="left", fill="x", expand=True, padx=6)
    count_lbl = ttk.Label(trow, text="0/100")
    count_lbl.pack(side="left")
    ttk.Label(f, text="Caption (the text under the video, hashtags go here)").pack(anchor="w", padx=10)
    caption = tk.Text(f, height=7, wrap="word")
    caption.pack(fill="x", **pad)

    shorts_var, synth_var, paid_var = tk.BooleanVar(value=True), tk.BooleanVar(value=False), tk.BooleanVar(value=False)
    priv_var = tk.StringVar(value="public")
    ttk.Checkbutton(f, text="Add #Shorts (for vertical videos up to 3 minutes)", variable=shorts_var).pack(anchor="w", padx=10)
    ttk.Checkbutton(f, text="Contains realistic AI-generated or altered content (tick this if it does)", variable=synth_var).pack(anchor="w", padx=10)
    ttk.Checkbutton(f, text="Contains a paid promotion or sponsorship", variable=paid_var).pack(anchor="w", padx=10)
    prow = ttk.Frame(f)
    prow.pack(fill="x", **pad)
    ttk.Label(prow, text="Who can watch").pack(side="left")
    ttk.Combobox(prow, textvariable=priv_var, values=["public", "unlisted", "private"], state="readonly", width=10).pack(side="left", padx=6)

    post_btn = ttk.Button(f, text="Review and post")
    post_btn.pack(anchor="w", **pad)
    bar = ttk.Progressbar(f, maximum=100)
    bar.pack(fill="x", **pad)
    box = tk.Text(f, height=7, state="disabled", wrap="word")
    box.pack(fill="both", expand=True, **pad)

    def update_post_state(*_):
        n = len(title_var.get())
        count_lbl.configure(text=f"{n}/100")
        ok = bool(state["video"]) and bool(title_var.get().strip()) and n <= 100 and bool(load_login_safe())
        post_btn.configure(state="normal" if ok else "disabled")

    def load_login_safe():
        try:
            return load_login()
        except Exception:
            return None
    title_var.trace_add("write", update_post_state)

    def busy(b):
        def _():
            for x in (link_btn, unlink_btn, post_btn, help_btn):
                x.configure(state="disabled" if b else "normal")
            if not b:
                refresh_account()
        q.put(_)

    def show_help():
        messagebox.showinfo("Set up YouTube posting", (
            "One-time setup (about 5 minutes):\n\n"
            "1. Go to console.cloud.google.com and create a project.\n"
            "2. Search 'YouTube Data API v3' and press Enable.\n"
            "3. OAuth consent screen: choose External, fill in the names, and add your own Google email as a test user. "
            "Then press 'Publish app' so your sign-in does not expire every week (the 'unverified app' warning is normal for your own app).\n"
            "4. Credentials > Create credentials > OAuth client ID > type 'Desktop app'. Download the JSON file.\n"
            "5. Come back here, press 'Link YouTube...', choose that file, and sign in on Google's page.\n\n"
            "When it says linked, you can delete the JSON file. Your login is kept in Windows Credential Manager."))

    def link_worker(path):
        try:
            q.put("Opening your browser. Sign in with the Google account that owns your YouTube channel...")
            email = link_youtube(path)
            q.put("Linked" + (f" as {email}" if email else "") + ". You can delete the JSON file now.")
        except Exception as e:
            q.put("ERROR: " + str(e))
        finally:
            busy(False)

    def on_link():
        p = filedialog.askopenfilename(title="Choose the client_secret JSON file you downloaded from Google",
                                       filetypes=[("JSON", "*.json"), ("All files", "*.*")])
        if p:
            busy(True)
            threading.Thread(target=link_worker, args=(p,), daemon=True).start()

    def on_unlink():
        if messagebox.askyesno("Unlink", "Remove this account from the app and revoke its access at Google?"):
            busy(True)

            def w():
                try:
                    unlink_youtube(q.put)
                    q.put("Unlinked.")
                except Exception as e:
                    q.put("ERROR: " + str(e))
                finally:
                    busy(False)
            threading.Thread(target=w, daemon=True).start()

    def post_worker(path, body):
        try:
            q.put("Uploading... keep this window open.")
            vid = post_to_youtube(path, body, lambda p: q.put(lambda: bar.configure(value=p)))
            url = f"https://www.youtube.com/watch?v={vid}"
            q.put(lambda: bar.configure(value=100))
            q.put("Done! Your video: " + url)
            q.put("YouTube may take a few minutes to finish processing it.")
            q.put(lambda: webbrowser.open(url) if messagebox.askyesno("Posted", "Posted! Open it in your browser?") else None)
        except Exception as e:
            q.put("ERROR: " + explain_error(e))
        finally:
            busy(False)

    def on_post():
        d = load_login_safe()
        title = title_var.get().strip()
        body = build_body(title, caption.get("1.0", "end"), shorts_var.get(), priv_var.get(), synth_var.get(), paid_var.get())
        size_mb = os.path.getsize(state["video"]) / 1e6
        summary = (f"Account:  {d.get('email') or 'your linked Google account'}\n"
                   f"Video:  {os.path.basename(state['video'])}  ({size_mb:.0f} MB)\n"
                   f"Title:  {body['snippet']['title']}\n"
                   f"Visible to:  {priv_var.get().upper()}\n"
                   f"AI content declared:  {'yes' if synth_var.get() else 'no'}     Paid promotion:  {'yes' if paid_var.get() else 'no'}\n\n"
                   f"Caption:\n{body['snippet']['description'] or '(none)'}\n\nPost this now?")
        if messagebox.askyesno("Check before posting", summary):
            bar.configure(value=0)
            busy(True)
            threading.Thread(target=post_worker, args=(state["video"], body), daemon=True).start()

    help_btn.configure(command=show_help)
    link_btn.configure(command=on_link)
    unlink_btn.configure(command=on_unlink)
    post_btn.configure(command=on_post)
    q.put("Link your account once, then pick a video, write your title and caption, and press Review and post.")
    refresh_account()
    pump()
    root.mainloop()


if __name__ == "__main__":
    main()
