# CarScan

## Basis AWS access

Use AWS CLI v2 with the `basistech` IAM Identity Center profile. If needed,
run `command aws configure sso --profile basistech` with the start URL and
SSO region printed by `make whoami`. The application runs in `us-east-2`.

With direnv, review `.envrc` and run `direnv allow` after changes.
`AWS_PROFILE` selects the Basis profile, `AWS_REGION` selects the application
region, and `OP_BYPASS_AWS=1` tells compatible shell wrappers to skip 1Password.
Keep optional workstation settings in the ignored `.env.local`.

- `make login` (also `make aws-login`) reuses a valid session or starts SSO and verifies the Basis account.
- `make whoami` checks the identity without starting an interactive login.
- `make login-device` starts a new device-code login for use in a browser of your choice.
- `make logout` requires confirmation because AWS clears cached SSO sessions across profiles.

Use `AWS_REGION=local make check` for local services without SSO.
Both SAM deployment targets require `AWS_REGION=us-east-2`, check the Basis
identity before building, and run checks before deployment.
