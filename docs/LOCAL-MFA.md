# Use an authenticator app with your password

Local multi-factor authentication (MFA) adds a second step after your password. [Microsoft sign-in](SSO.md) has its own checks.

## Set up your app

1. Follow the prompt after entering your password, or open **Account → Authenticator app**.
2. In your authenticator app, add an account and scan the QR code. If you cannot scan it, enter the key shown on screen without spaces. Keep the key private.
3. Enter the six-digit code in Assizio and confirm. Enter your password too if asked.
4. Save the ten recovery codes somewhere safe, separate from your phone. Each works once.

Next time, enter your password and then the current code. If it fails, check that your phone sets the time automatically and try a fresh code.

## If you lose your phone

Use a recovery code in place of the six-digit code. Open **Account → Authenticator app** to remove the old app if permitted. If an app is compulsory, ask another administrator to remove it so you can enrol again. **Make new recovery codes** cancels all previous codes.

If you have no codes left, contact an administrator. If you are the only administrator, contact whoever manages the server.

## For administrators

Under **Settings → People and sign-in → Sign-in**, change **Authenticator app for password sign-in**. The default requires an app for administrators, including break-glass accounts. You can require one for everyone or leave enrolment optional.

For a locked account, open **Register users**, select the person and choose **Unlock**. If the phone is lost, verify the person’s identity before removing their authenticator app.
