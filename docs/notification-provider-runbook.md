# Notification provider setup

Use separate development and production resources. Keep provider secrets in the dev API `.env` or the production service's secret environment. The local app can continue using Mailpit for ordinary development. This runbook verifies one test message per channel before wiring automated Planner notifications.

## Postmark email

1. Create separate Postmark servers for dev and prod. Use a sandbox server to test submission without delivering email. To verify inbox delivery, use an approved sending server and one controlled test inbox. [Postmark sandbox mode](https://postmarkapp.com/developer/user-guide/sandbox-mode/server-sandbox-mode)
2. Add the Centrail sending domain under **Sender Signatures**. Copy the DKIM TXT and custom Return-Path CNAME from Postmark into the domain's DNS. Review the existing DMARC record before any changes. If the domain has no policy, the initial monitoring policy is `p=none`. Verify the domain and confirm that `no-reply@centrail.online` and `alerts@centrail.online` are available as senders. [Postmark domain verification](https://postmarkapp.com/support/article/how-do-i-verify-a-domain)
3. Enable SMTP access for the intended transactional stream. Set `SMTP_HOST=smtp.postmarkapp.com`, `SMTP_PORT=587`, and `SMTP_STARTTLS=true`. Set `SMTP_USERNAME` and `SMTP_PASSWORD` to the access key and secret from the stream's SMTP token. Set `EMAIL_FROM_ACCOUNT=no-reply@centrail.online` and `EMAIL_FROM_ALERTS=alerts@centrail.online`. Leave `EMAIL_ACCOUNT_STREAM` blank when using a stream-scoped SMTP token. With server-token authentication, use the server token in both SMTP credential fields and set `EMAIL_ACCOUNT_STREAM` to the intended stream ID. [Postmark SMTP settings](https://postmarkapp.com/developer/user-guide/send-email-with-smtp)
4. From the API repo, with its Python dependencies installed and development settings loaded, run `python -m scripts.check_notification_provider email test-inbox@example.com`, replacing the address with your test inbox. Check Postmark Activity, then the inbox if using a sending server. SMTP acceptance confirms submission only.
5. Once the delivery receiver is deployed, configure the transactional stream's delivery and bounce notifications to the HTTPS API at `/webhooks/postmark` with HTTP Basic authentication. Keep the webhook credentials separate from SMTP credentials. Verify the callback using a test event and check the corresponding event in Postmark. [Postmark webhook setup](https://postmarkapp.com/developer/webhooks/webhooks-overview)

## Africa's Talking SMS

1. Use the **Sandbox** app in development. Create a sandbox API key and set `AT_USERNAME=sandbox` and `AT_API_KEY` in the local API environment. Leave `AT_SENDER_ID` empty for this test. Open the simulator and register a test number in international format. [Sandbox guide](https://help.africastalking.com/en/articles/1170660-how-do-i-get-started-on-the-africa-s-talking-sandbox)
2. Run `python -m scripts.check_notification_provider sms +254700000001`, replacing the example with the number registered in the simulator. Confirm the SMS appears in the simulator. Sandbox messages go to the simulator. [Sandbox and live environments](https://help.africastalking.com/en/articles/2189460-what-are-the-sandbox-and-the-live-environments)
3. Create a separate live app for production. In its dashboard, start the Sender ID application for Safaricom and Airtel. Collect the business and brand documents the provider requests. Record the submission date and verify the current fee in the provider dashboard before submitting. Set the production `AT_USERNAME` and `AT_API_KEY` to the live app credentials. Set `AT_SENDER_ID` after approval. [Kenya sender ID setup](https://help.africastalking.com/en/articles/407085-how-do-i-set-up-my-sender-id-in-kenya-or-uganda)
4. Once the delivery-report receiver is deployed, register its HTTPS URL. Confirm the provider's callback IP ranges before configuring the reverse proxy allowlist. Set the live wallet top-up process and low-balance alert recipient in the provider dashboard. Verify a callback reports delivery for an approved test send. [Delivery report statuses](https://help.africastalking.com/en/articles/16150386-messaging-error-codes)

## Firebase browser push

1. Create a Firebase project and register a Centrail web app for each environment. In each project's Cloud Messaging settings, enable the required registration API and generate the web push key pair. Copy the web app configuration and the public VAPID key. Keep service-account credentials server-side for later delivery work. The browser check uses only the public configuration and public push key. [Firebase web setup](https://firebase.google.com/docs/cloud-messaging/web/get-started)
2. In the API repo run `python -m http.server 13015 --bind 127.0.0.1 --directory scripts/firebase-smoke`. Open `http://localhost:13015` in a browser with push support. Paste the public web app configuration as JSON and the public push key, then choose **Enable test notifications**. The permission prompt only opens after that action.
3. In Firebase Messaging, send a test notification to the displayed registration token. Put the test tab in the background and verify the notification appears. Use **Remove test subscription** afterward. Keep the token out of tickets and logs. The test tool uses the registration-token flow supported by Firebase's console test dialog. [Send a test message](https://firebase.google.com/docs/cloud-messaging/web/get-started#send_a_test_notification_message)
4. Record the dev project, browser and result. Record the production web app and its public config alongside the production UI environment. When the UI integrates push, it must register its service worker and request permission from the deployed Centrail HTTPS origin. A localhost check verifies the Firebase project and test browser.

## Release checks

| Channel | Record the result |
| --- | --- |
| Email | Dev submission in Postmark Activity and inbox receipt when using a sending server |
| SMS | Simulator receipt and live sender ID application submission date |
| Browser push | Dev test notification displayed on the opted-in browser |
| Callbacks | Reachable HTTPS receivers and verified provider test events |

The current setup tools send test messages only. Callback receivers, publishing the app's production push integration and automated Planner delivery require their application flows and a deployed API before provider callbacks can be enabled.
