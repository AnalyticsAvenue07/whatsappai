# Meta WhatsApp Cloud API Operational Configuration Checklist

If the backend runtime logs show:

```
(#131030) Recipient phone number not in allowed list
```

or

```
(#132001) Template name does not exist in the translation
```

**STOP blaming the backend code.** The application is executing properly, correctly identifying permanent provider restrictions, persisting the failure in the queue/timeline, and suppressing retry loops.

Follow this checklist to resolve the external Meta Business / Meta Developer Console configuration.

---

## Checklist 1: Recipient Allowlisting (Fixes Error 131030)

When your Meta Developer App is in **Development Mode**, Meta restricts outbound WhatsApp Cloud API messages to explicitly allowed test recipient phone numbers.

### Steps to Resolve:
1. Open the [Meta Developer Console](https://developers.facebook.com/).
2. Select your App (Phone Number ID: `1254029217798306`).
3. Navigate to **WhatsApp** → **API Setup** (or **Getting Started**).
4. Locate the **To** (Recipient phone number) dropdown.
5. Click **Manage phone number list** (or **Add Phone Number**).
6. Enter the candidate phone number (e.g. `+91 9025279547` or `919025279547`).
7. Enter the verification code sent via WhatsApp/SMS to that candidate device.
8. Once verified, trigger a retry in the CRM or submit a new fresh lead.

---

## Checklist 2: Production Access / App Mode (Permanent Fix for 131030)

To send WhatsApp messages to any arbitrary candidate without prior allowlisting:

1. In the Meta Developer Console, check the App header for **App Mode** (Development vs Live).
2. Ensure Business Verification is completed in **Meta Business Manager**.
3. Under **WhatsApp** → **App Review / Permissions**, request **Advanced Access** for `whatsapp_business_messaging`.
4. Switch App Mode from **Development** to **Live**.

---

## Checklist 3: Message Template Verification (Fixes Error 132001)

The automated greeting uses template `aa_freshlead_welcome_v1`.

### Verification Steps:
1. Go to [Meta Business Manager](https://business.facebook.com/) → **Account Quality** / **WhatsApp Manager**.
2. Select your WhatsApp Business Account (WABA).
3. Navigate to **Message Templates**.
4. Verify that template `aa_freshlead_welcome_v1` exists.
5. Verify the template **status is APPROVED** (not Pending or Rejected).
6. Verify the language code matches `en_US` (or `en`).
7. Verify the template parameters count:
   - Variable `{{1}}`: Candidate name
   - Variable `{{2}}`: Assigned consultant name
8. If the template name differs or is not approved, create and submit it for approval in Meta Business Manager.

---

## Checklist 4: Access Token & Phone Number ID

Verify `.env` configuration:

- `WHATSAPP_PHONE_NUMBER_ID`: `1254029217798306`
- `WHATSAPP_CLOUD_ACCESS_TOKEN`: Valid System User permanent token with `whatsapp_business_messaging` permissions.
- `WHATSAPP_TRANSPORT`: `cloud_api`

---

## Operational Operator Retry

Once the recipient is allowlisted or the app is switched to Live mode:
- The system allows an operator to reset the queue status of lead 514 from `FAILED` to `PENDING` in `lead_communication_queue`.
- The worker will automatically pick up the task and dispatch the greeting through Meta Cloud API.
