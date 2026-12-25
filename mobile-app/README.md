# Unleash Mobile (Native Android App — Expo / React Native)

True native Android app connecting securely to your local Unleash-Agent backend (`backend/api/mobile_router.py`) with **over-the-air updates (`expo-updates`)** so UI & feature updates arrive online without reinstalling the `.apk`.

## Screens
- **Chat** — message your active Chat Arena model from your phone
- **Call** — live voice-reply mode (`expo-speech` spoken responses, mute, stop speaking)
- **Lab** — `Suggestions` (`Approve` / `Dismiss` / `Got it`), `Sim Lab` runs, and `Self-Patches` (`Apply` / `Rollback`)
- **Laptop** — live Battery/RAM/GPU status, volume/lock/open-app controls, active task cancel, and on-demand Screen View

## Build Installable `.apk` & Push Online Updates (Free Expo Cloud)
```bash
cd mobile-app
npm install
npx eas-cli login
npx eas-cli init
npx eas-cli build --platform android --profile preview
```
Install the generated `.apk` once on your Android phone.

To push future UI/feature updates **online without reinstalling**:
```bash
npx eas-cli update --branch production --message "Update description"
```

## Pairing With Your Laptop
1. Start Unleash-Agent on your PC (`http://127.0.0.1:8001`).
2. Open `http://127.0.0.1:8001/api/mobile/pair-info` on your PC to copy your pairing token.
3. On your phone (on same Wi-Fi, or securely over **Tailscale**), open Unleash Mobile and enter `http://<laptop-tailscale-ip>:8001` + the pairing token.
