# Texting countries

A text to a country fails with [error 21408](https://www.twilio.com/docs/api/errors/21408) until that country is allowed on Twilio's Geo Permissions page. Twilio changes these settings only in its Console ([error 30649](https://www.twilio.com/docs/api/errors/30649)), so one script lists the countries Hail can text and makes a second one that ticks the chosen ones in the browser. A person looks at the result and saves.

Run this after a price refresh, after a new country gets a sender, or when a text fails with 21408.

## Steps

1. Refresh the carrier prices when they are old (the date is at the top of `core/hailhq/core/sms_prices.py`): `uv run scripts/sender_id_corridors.py --prices`.
2. See the countries. Each one in the Allow list shows Twilio's highest price for one text segment, in US dollars:

   ```bash
   uv run python scripts/ops/texting_countries.py
   ```

3. Choose the countries to turn on from the Allow list, then print the browser script for their codes, such as `SE DE US` (it needs the Twilio keys in `.env`, only to read Twilio's own country names):

   ```bash
   uv run python scripts/ops/texting_countries.py --js <codes>
   ```

4. Sign in to Twilio as an account Owner or Admin and open [Geo Permissions](https://console.twilio.com/us1/develop/sms/settings/geo-permissions). Open the browser console, paste the script, press Enter.
5. Read the counts it prints. Tick by hand what it lists as "Not found" or "Not ticked". "One box for several places" names the boxes that also turn on another place: clear one if that place must stay off.
6. Press **Save geo permissions**, then **Update geo permissions**. When Twilio lists High Risk countries, read them, tick **I Acknowledge this risk**, then press **Enable Geo Permissions**.

## Which countries

| Group     | Rule                                                     |
| --------- | -------------------------------------------------------- |
| Allow     | A Hail sender reaches it, and Twilio lists a price there |
| Leave off | No sender reaches it, or no known price                  |

Allow means it can be turned on. Choose a country only when customers pay more for a text there than Twilio's highest price, and its fraud risk is acceptable.

Phone check codes use the same senders. In a country that is not ticked, Twilio refuses the code text and Hail answers `422` on `method`: onboarding then calls the phone with the code. Code texts abroad count toward the daily cost limit on trial texts (`ABROAD_DAY_COST_LIMIT_MICROS`); past it, codes go by call.

The script only ticks. To stop texts to a country, clear its box by hand on the same page and save. Code: [`scripts/ops/texting_countries.py`](../../scripts/ops/texting_countries.py).
