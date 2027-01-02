# Helcim Integration

Card-present payments for **ERPNext v16** Point of Sale, using Helcim's Payment Hardware API (Smart Terminal / Card Reader Gen 3), plus online card payments for webshop orders and Payment Requests through HelcimPay.js. The app depends on Frappe, ERPNext, and the `payments` app. It does not import retail, outlet, or other custom apps. Each till is a **Helcim Terminal** row linked to a standard **POS Profile**.

Currency for the first store is CAD.

## What the cashier does

1. Ring the sale in standard Desk Point of Sale (not POS Awesome).
2. Enter cash or other non-card modes as usual. Only the Helcim portion is sent to the reader.
3. Press **Charge on Helcim**. The reader prompts for tap, chip, or PIN.
4. When Helcim reports **Approved**, the Helcim payment row is filled in (`amount`, standard `reference_no` = Helcim `transactionId`). Then complete the order.
   Picking the Helcim line goes to the charge button. Its amount is only filled in after approval, and a sale cannot be completed with another payment while the reader may still charge the card.
5. A decline, customer cancel, or timeout leaves the invoice as a draft. Retrying creates a new `invoiceNumber`. It does not reuse the previous attempt.

The POS polls every 2 seconds, which is what works on a store LAN where Helcim cannot reach the site. When the public webhook is reachable, the same update is also published over realtime.

A **202** from Helcim means the reader was asked to take the card. It does not mean the payment succeeded. The app waits for `GET /card-transactions/{id}` or `GET /card-transactions?invoiceNumber=...`.

If the wait times out and Helcim later approves, the payment is applied to the draft and the cashier is told not to charge again. If the invoice was already submitted, the approval is flagged for a manager and is not refunded automatically.

## DocTypes

| DocType | Role |
|---|---|
| Helcim Settings | Single, for the register and the online shop. A switch for each, test mode, API tokens, webhook verifier, currency, Mode of Payment, timeout (default 30 seconds). Registers Payment Gateway `Helcim`. |
| Helcim Online Checkout | One HelcimPay.js session per Payment Request attempt, with the invoice number sent to Helcim. Holds `secretToken` on the server only. |
| Helcim Terminal | Maps a 4-character device code to a POS Profile. Nickname, model, active, default. |
| Helcim Transaction | One row per attempt. Status: Pending, Approved, Declined, Cancelled, Timed Out, Refunded, Reversed. |
| Helcim Webhook Receipt | Deduplicates Helcim `webhook-id` deliveries. |

`Sales Invoice Payment` keeps the Helcim id in the standard `reference_no` field. Two custom fields are added: `helcim_transaction` and `helcim_card_type`. They are not copied onto a duplicated invoice.

## API

Server methods (the token never goes to the browser):

- `helcim_integration.api.pos.test_connection`
- `helcim_integration.api.pos.ping_terminal`
- `helcim_integration.api.pos.start_purchase`
- `helcim_integration.api.pos.get_status`
- `helcim_integration.api.pos.recheck_transaction`
- `helcim_integration.api.pos.refund_transaction`
- `helcim_integration.api.pos.reverse_transaction`

`helcim_integration/api/client.py` is the HTTP client. It does not import Frappe. Hosts:

- Production: `https://api.helcim.com/v2`
- Test mode: the same host with the test account's token. Without a test token, Test Mode refuses to charge; it never uses the live token.

Hardware purchase, ping, and Interac debit refund do not send `idempotency-key` (Helcim does not document it there). `POST /payment/refund` and `POST /payment/reverse` require a 25–36 character `idempotency-key`. One Pending attempt is allowed per device. Each attempt gets its own `invoiceNumber`.

Interac debit (`cardType` `DB` or `IN`) is refunded on the reader with the original card after the batch is closed. A full return while the batch is still open is a void (`POST /payment/reverse`). Credit-card refunds use `POST /payment/refund` and do not need the customer present. If a refund or void gets no answer from Helcim (for example a network timeout), its row stays Pending and no further refund or void is allowed on that sale until a manager checks Helcim and sets the row's status. Helcim keeps an idempotency key for only five minutes, so a later retry with a new key could refund the customer twice.

## Webhook

Helcim rejects deliver URLs that contain the word "helcim". Register:

```text
https://<your-site>/terminal-payments/webhook
```

Subscribe to `cardTransaction` and `terminalCancel`. The handler checks the Svix-style HMAC (`webhook-id.webhook-timestamp.raw body`, key = base64-decoded verifier token), deduplicates on `webhook-id`, and then loads `GET /card-transactions/{id}` before it changes a payment. Helcim retries for about ten hours, so old timestamps are accepted. The signed body is stored on the Helcim Webhook Receipt before it is queued. If processing fails, or the queued job never runs, the minute sweep retries it (up to 10 attempts). A processed id is ignored.

`before_submit` on POS Invoice and Sales Invoice refuses a Helcim tender that is not backed by an Approved Helcim Transaction for that amount. Consolidated Sales Invoices (POS Closing) are checked against the POS Invoices on their items, because ERPNext merges payment rows. Cancel is blocked until the card payment has been refunded or reversed.

## Example terminal setup

Create this as data after install. Do not put it in code, and do not put API tokens in Git or in chat.

| Field | Value |
|---|---|
| Nickname | `MAIN COUNTER POS` |
| Device code | `AB12` |
| Model | Card Reader GEN3 |
| POS Profile | Main Store |
| Currency | CAD |
| Company | Example Company |

The reader must be online, logged in, and in **Paired** mode. Standalone mode returns HTTP 409 and the attempt is cancelled in ERPNext (nothing was charged).

The app adds the `Helcim Card` Mode of Payment (type Bank) to every POS Profile: on install, on the first migrate after an update, and when a POS Profile is created. It is never the default method. If you take it off a profile, it stays off. If Helcim Settings already names another Mode of Payment, that one is used, and with a Company set there, only that company's profiles get it. Do not reuse the Clover mode.

ERPNext needs an account per company for a payment method. The app uses, in this order, the account of `Credit Card`, the company's Default Bank Account, or a new `Helcim Card` bank account. To keep Helcim's money apart, change the account in the Mode of Payment.

Until Helcim is enabled and has an API token, picking `Helcim Card` at the till shows that Helcim isn't set up yet, and an order with an amount on it can't be completed.

Recommended Helcim token permissions: General Read, Settings Read, Transaction Processing Admin (Admin is required for refund and reverse). The same token can serve the online shop if its API Access Configuration also has the checkout integration box ticked, with this site's address.

## Bench install

From a bench that already has Frappe 16 and ERPNext 16.33 or newer:

```bash
cd ~/frappe-bench
bench get-app <git-url-of-this-repo>
bench --site <site> install-app helcim_integration
bench --site <site> migrate
bench build --app helcim_integration
bench --site <site> clear-cache
```

Restart workers after install so the webhook CSRF exemption is imported in each web process (`bench restart`).

On Frappe Cloud: add the app from Git, validate, deploy the bench group, then install it on the site. Take a site backup before the update. Deploy outside peak store hours and test a small live charge before going live.

### After install

1. Open **Helcim Settings**. Turn on **Test Mode** until a developer test account is ready. Paste the API token and webhook verifier into the Password fields. Set currency `CAD`, the Helcim Mode of Payment, and the company. Save. The webhook URL is filled from the site host (`host_name` in site config should be the public HTTPS host).
2. Check that the POS Profile has the **Helcim Card** Mode of Payment, which the app adds, and that its account is right.
3. Create the **Helcim Terminal** row (table above).
4. Paste `/terminal-payments/webhook` (full HTTPS URL) into Helcim → All Tools → Integrations → Webhooks.
5. Open the terminal list and use **Ping** (or the POS **Ping reader** button). The device should show a message. A wrong code is HTTP 404.
6. Ring a small test sale and use **Charge on Helcim**.

Switching to live processing is a new production token with **Test Mode** unchecked. Test cards on a production reader are declined and may incur fees. Do not settle batches from this app. Helcim's default close (5 PM America/Edmonton unless the account says otherwise) is left alone.

To refund at the till, open the sale in **Recent Orders**, press **Return**, then **Refund to card** on the payment screen. The app voids a full amount while the batch is open, refunds a credit card through Helcim, and sends Interac debit to the reader. Part of a debit sale can only be refunded after the batch closes.

Refund and reverse are limited to System Manager, Accounts Manager, and Sales Manager, plus the roles listed under **Roles That May Refund** in Helcim Settings. Anyone who can sell on the POS Profile can charge. `Reverse Open Batch On Cancel` is off until someone turns it on.

The daily reconciliation job flags mismatches on Helcim Transaction and in the **Helcim Reconciliation** report. It does not refund or settle.

## Online card payments (HelcimPay.js)

A customer paying a webshop order, or a Payment Request email, is sent to `/helcim_checkout`. The server calls `POST https://api.helcim.com/v2/helcim-pay/initialize` for the Payment Request amount and CAD, stores the `secretToken` on **Helcim Online Checkout**, and returns only the `checkoutToken`. The page loads `https://secure.helcim.app/helcim-pay/services/start.js`, opens `appendHelcimPayIframe`, and posts the SUCCESS payload back. The server checks the SHA-256 hash, amount, currency, and that the request is not already paid, then calls the Payment Request `on_payment_authorized` flow (Payment Entry). A second submit does not pay twice.

A shopper can close the page right after paying, so the browser is not the only way a payment is booked. Each attempt sends Helcim its own invoice number (`invoiceRequest`), and the app finds the payment by that number:

- from the `cardTransaction` webhook, at once;
- from a check every two minutes while the payment window is valid, and hourly for a day, which also works without webhooks;
- before a new payment window opens for the same request.

Each payment is booked once. A payment that can't be booked (another amount, a cancelled request, an order that was already paid) stays on Helcim Online Checkout as Failed with the reason, goes to the Error Log, and is never refunded automatically. If Helcim refuses the invoice number, the shopper can still pay, but that payment is only booked from the browser.

HelcimPay.js needs HTTPS, except on localhost. If the page is plain HTTP, the online shop is off in Helcim Settings or there is no API token, or the payment window does not load, the shopper sees a short message and a link back to the order or `/shop`. Internal errors and tokens stay off that page; details go to the server log.

The online shop uses the **API Token** in Helcim Settings (or the **Test API Token** in Test Mode). Fill in **Online API Token** only if you want a separate, more limited token for the website. The shop then always uses that one, also in Test Mode.

Updating from a version with **Helcim Online Settings**: migrate moves its switch and token to Helcim Settings and removes the page. Update the Retail Store app at the same time if the site uses its shop.

### Admin setup on a site

1. Install the `payments` app (and `webshop` for cart checkout). Then install or migrate this app.
2. Open **Helcim Settings**. Enter the API token if it is not there yet, check **Enabled in the Online Shop**, and save.
3. Create a **Payment Gateway Account** for gateway `Helcim`, the company, and the bank or clearing account that should receive online card payments.
4. In **Webshop Settings**, enable checkout and set **Payment Gateway Account** to that account. Set the payment success URL (Orders, Invoices, or My Account).
5. In Helcim: All Tools → Integrations → API Access Configurations. Open the configuration of that token, check the HelcimPay.js checkout integration box, and add `https://<your-site>/helcim_checkout` (and the site origin). For a separate online token: General **Read** (to look payments up), Settings No access, Transaction Processing **Positive Transaction**. Domain checks are skipped on Helcim developer test accounts.
6. For a $1 test: sign in as a website customer, place a $1 order, click **Pay**, and complete the Helcim window with a test card.

The API token is never sent to the browser. Logs do not store card numbers or tokens.

## Development tests

These tests do not need a bench, MariaDB, Redis, or a Helcim account:

```bash
python -m pip install -e ".[dev]"
python -m pytest
```

`helcim_integration/api/client.py`, `signature.py`, `state.py`, and `helcim_pay.py` are pure Python. POS, webhook, `before_submit`, and online checkout tests use an in-memory Frappe stand-in. Online tests mock Helcim HTTP and never charge a card.

## Layout

```text
helcim_integration/
  hooks.py
  events.py                 # before_submit / before_cancel
  api/client.py             # Helcim HTTP, no Frappe
  api/pos.py                # whitelisted POS methods
  api/online.py             # HelcimPay.js initialize and complete
  api/helcim_pay.py         # response hash, no Frappe
  api/webhook.py            # signature, dedupe, apply
  api/state.py              # status rules, split tender, late approval
  www/helcim_checkout.html  # HelcimPay.js payment page, with a fallback message
  www/helcim_checkout.py    # can_pay / reason for the checkout page
  tasks/poll_pending.py
  tasks/reconcile.py
  www/terminal-payments/webhook.py
  public/js/pos_helcim.js
  helcim_integration/doctype/
```
