# Voice Monkey v3 Setup

1. Create a free account at `https://voicemonkey.io/`.
2. In the **Amazon Alexa** mobile app (same Amazon account as your Echo), enable the **Voice Monkey** skill.
   - Make sure you search in the app itself to avoid store-region mismatches (e.g., `amazon.es` vs `amazon.com.br`).
3. In the Voice Monkey dashboard, create a **Speaker** device targeting your Echo and copy:
   - `VOICEMONKEY_TOKEN` (API token)
   - `VOICEMONKEY_DEVICE` (speaker device ID)
4. Put both values into `bridge\.env` (UTF-8 without BOM). Never paste tokens into chat.
5. **Create the required Alexa Routine (Voice Monkey v3):**
   - Open **Alexa app → More → Routines → `+`**.
   - **When this happens:** `Smart Home` → `Alexa Voice Monkey v3` → `VM Speakers` → select your speaker device.
     *(If `Alexa Voice Monkey v3` does not appear yet, pull-to-refresh the Devices screen and wait ~1 minute.)*
   - **Add action:** `Skills` → `Voice Monkey`.
   - **From:** select the physical Echo device where audio should play.
   - Tap **Save**.
6. Test in the Voice Monkey dashboard (**Test** button) first, then test via:
   ```powershell
   Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8787/test-voice -ContentType "application/json" -Body '{}'
   ```

*(If your account uses a legacy v2 token, set `VOICEMONKEY_API_VERSION=v2` in `bridge\.env`.)*
