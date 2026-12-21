# Local security model

The Cockpit is designed to run on one Windows PC and listen only on `127.0.0.1` or `localhost`. The three dashboard ports share the same signed login session. Network binding to another host is rejected by the launcher and dashboard services.

## Roles

| Role | Access |
| --- | --- |
| CEO / owner | Operational telemetry, settings, account management, security audit, and local source files through Windows. |
| Supervisor / installer | Operational telemetry and the validated configuration and `.env` settings editor. |
| Telemetry user | Operational telemetry and charts only, plus authenticated start/stop from the local launcher. No code vault, shell command panel, local paths, debug endpoints, settings, or account administration. |

Authorization is checked by the service on each request. Hiding a tab is only a usability measure; the API also denies restricted actions. Unknown routes require a valid login by default. Configuration edits are YAML-validated, backed up under `.security/settings-backup`, and require a service restart to take effect. Environment editing blocks runtime variables that could inject Python code or expose the service to a network.

## First account and daily use

From a PowerShell terminal opened in the project folder with its virtual environment active, create the first CEO account:

```powershell
python security_manager.py create-user --username YOUR_NAME --role ceo
```

The password is entered invisibly, must be at least 14 characters, and is stored as a salted scrypt hash. There are no default credentials. CEOs can add supervisor and telemetry accounts from **Access & Security**. Share passwords through a private channel and give each operator a separate account.

Account records, the signing key, audit events, and protected settings backups live in `.security/`, which is excluded from Git. Back up this directory securely. If the session key is lost, existing sessions become invalid; if the account database is also lost, create a new CEO account from the local console.

## Limits of application roles

These roles govern Cockpit web pages and APIs. They do not replace Windows account permissions. Anyone who can sign into the Windows account that owns the project can read or alter its files, copy the Python application, or stop its processes. For separate operators, use separate Windows accounts and NTFS permissions so telemetry users cannot read the project directory, `.env`, `.security`, or source files. The CEO should retain Windows administrator access and protected backups.

The browser must download the UI code it runs, so this design cannot conceal the React front end from a technically capable local user. The server-side Python source and credentials are not served to telemetry users. This is access control and defense in depth, not DRM; preventing an authorized PC operator from copying application files requires controlling Windows access to the PC and project folder.

Do not bind these HTTP services to a LAN address or expose their ports through the router/firewall. Remote access requires a separately designed TLS, VPN, and device-authentication layer.
