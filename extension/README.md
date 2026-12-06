# Argos Browser Extension (Chrome, Firefox, Safari)

Build all browser targets cleanly:

```sh
python3 extension/build.py
```

Outputs:
- **Chrome / Edge / Brave (`extension/dist/chrome`)**: Open `chrome://extensions`, enable Developer mode, click **Load unpacked**, and select `extension/dist/chrome`.
- **Firefox (`extension/dist/firefox`)**: Open `about:debugging#/runtime/this-firefox`, click **Load Temporary Add-on...**, and choose `extension/dist/firefox/manifest.json` (or upload `argos-extension-firefox.zip` to AMO).
- **Safari (`extension/dist/safari`)**: On macOS with Xcode installed, run:
  ```sh
  xcrun safari-web-extension-converter extension/dist/safari --app-name "Argos"
  ```
  Then build and enable the extension in Safari Preferences -> Extensions.

## Connecting to Your Argos Account
1. Sign in to `https://argos.awdball.com`.
2. Open the extension popup -> **Settings** -> click **Auto-connect from Argos tab** (or copy your token from **Account -> Browser Extension API Token**).
