# Git credentials

The **Credentials** menu stores SSH keys and API tokens for private Git
repositories. They are used only for Git access.

| Type | Repository URL | Setup |
| --- | --- | --- |
| SSH key | `git@host:org/repo.git` or `ssh://…` | Generate a key (or paste one without a passphrase), then add the public key to the repository (GitHub: *Settings → Deploy keys*) or to your account. |
| API token | `https://host/org/repo.git` | Paste the token and enter the host. It is only sent to that host, over HTTPS. |

Select the credential on a project (create, or *Edit Build Configuration*) or on
a release (*Source* and *Release resources* credential).

- Only the owner can see, select or delete a credential.
- Secrets are encrypted with a key derived from Django's `SECRET_KEY` and are
  never returned by the API. Changing `SECRET_KEY` means re-creating them.
- The first SSH connection records the server's host key; a later change of that
  key is rejected.
- Git dependencies listed directly in requirements files (`git+ssh://…`,
  `git+https://…`) do not use these credentials.
