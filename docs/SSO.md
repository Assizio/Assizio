# Sign in with Microsoft Entra ID

Choose **Sign in with Microsoft** and use your work account. Complete any extra checks Microsoft asks for. If the button is missing, ask an administrator whether Microsoft sign-in is enabled.

On your first sign-in, Assizio looks for your email address. If you have no account, your organisation may let you start with **Staff** access to your own items. Otherwise, ask an administrator to add you.

**Administrators** must link their own accounts first. Sign in with your password and choose **Account → Connect Microsoft account**. Linking ends your other sessions.

## Set up single sign-on as an administrator

1. Check that people can reach the register over HTTPS. Keep password sign-in available while you test.
2. In Microsoft Entra ID, register a single-tenant application. Add a **Web** redirect URI using the register’s public address followed by `/auth/entra/callback`, for example `https://assets.example.org/auth/entra/callback`.
3. Under **Token configuration**, add the optional ID token claims `amr` and `acct`. Create a client secret and copy its **value** before leaving the page.
4. In Assizio, open **Settings → People and sign-in → Sign-in**. Choose **Change** beside **Microsoft sign-in**. Enter the directory (tenant) ID, application (client) ID, secret value and register address without the callback path.
5. Choose whether first sign-in may create Staff accounts. Keep multi-factor authentication required, switch on Microsoft sign-in and choose **Save changes**.
6. Compare the displayed redirect URI with the Web URI in Entra. They must match exactly. Test in a private browser window with an authorised account.

Before turning off general password sign-in, mark an administrator with a working password as **break-glass** under **Register users**. Test that account and store its [local MFA recovery codes](LOCAL-MFA.md) securely. It gives you access if Microsoft sign-in fails.
