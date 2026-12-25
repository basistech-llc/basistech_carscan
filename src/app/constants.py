# CarScan's Google Workspace access policy is part of the deployed package.
# The callback verifies both the hosted domain and the verified email domain.
# Signed sessions are checked again against this same list on every request.
# There is no runtime configuration override or implicit subdomain allowance.
# Changes require review and redeployment of the Lambda application.
ALLOWED_DOMAINS = ("basistech.com",)
