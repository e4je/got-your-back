GYB
============================
Got Your Back (GYB) is a command line tool for backing up your Gmail messages to your local computer. It uses Gmail's API over HTTPS.

[![Build Status](https://travis-ci.org/jay0lee/got-your-back.svg?branch=master)](https://travis-ci.org/jay0lee/got-your-back)
# Quick Start
## Linux / MacOS
Open a terminal and run:
```
bash <(curl -s -S -L https://gyb-shortn.jaylee.us/gyb-install)
```
this will download GYB, install it and start setup.
## Windows
Download the MSI Installer from the [GitHub Releases] page. Install the MSI and you'll be prompted to setup GYB.

# Downloads
You can download the current GYB release from the [GitHub Releases] page.

# Documentation
The GYB documentation is hosted in the [GitHub Wiki]

# Mailing List / Discussion group
The GYB mailing list / discussion group is hosted on [Google Groups].  You can join the list and interact via email, or just post from the web itself.

# Author
GYB is maintained by <a href="mailto:jay0lee@gmail.com">Jay Lee</a>. Please direct "how do I?" questions to [Google Groups].

[GitHub Releases]: https://github.com/jay0lee/got-your-back/releases
[GitHub]: https://github.com/jay0lee/got-your-back/tree/master
[GitHub Wiki]: https://github.com/jay0lee/got-your-back/wiki
[Google Groups]: http://groups.google.com/group/got-your-back

## HTTP proxies and keyless Gmail backups

Install the updated requirements (or rebuild the executable). Older binaries
without PySocks may connect directly during API discovery after OAuth succeeds.
PowerShell example for a local HTTP proxy, using the port of your own proxy:

```powershell
$env:HTTP_PROXY = $env:HTTPS_PROXY = "http://127.0.0.1:8080"
$env:NO_PROXY = "localhost,127.0.0.1"
```

For a **new** Gmail-only project, run
`python gyb.py --action create-project --keyless-project --email admin@example.com`.
This skips private key download and organization IAM changes. For an existing
service account, skip creation. Enable IAM, IAM Service Account Credentials,
and Gmail APIs. Grant the interactive operator iam.serviceAccounts.signJwt
on that service account only. This is a powerful permission. Use a dedicated
service account and restrict who can sign as it. A Workspace super admin must
authorize its numeric OAuth client ID for domain-wide delegation with only
`https://www.googleapis.com/auth/gmail.readonly`.

```powershell
$sa = "backup@example-project.iam.gserviceaccount.com"
python gyb.py --action count --email user@example.com --impersonate-service-account $sa
python gyb.py --action backup --email user@example.com --impersonate-service-account $sa --local-folder ./user-backup
```

Sign in as the authorized operator when prompted. This mode uses interactive
Cloud OAuth for each invocation and is intended for short runs. It does not
persist a refresh token for unattended jobs. Only count and backup are supported.
The original --service-account file-based workflow remains available.
