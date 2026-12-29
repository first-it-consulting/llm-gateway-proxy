# Security Policy

## Reporting a vulnerability

Please report security issues privately through
[GitHub's advisory form](https://github.com/first-it-consulting/llm-gateway-proxy/security/advisories/new)
rather than a public issue.

Include what an attacker can do, the steps to reproduce it, and the version or
image tag. Remove real keys and tokens from anything you attach.

## Supported versions

The latest release is the only supported version.

## What this proxy handles

Worth knowing when judging whether something is a vulnerability:

- **Upstream credentials.** API keys, the mTLS client certificate and
  `CUSTOM_HEADER_*` values belong to one upstream each. Any way to make the
  proxy send them to another upstream, or to reveal them in a log, an error or
  `/health`, is a security issue.
- **Conversation content** passes through to the upstream chosen by the model
  name. The proxy does not store it. With `LOG_LEVEL=DEBUG` it does log the full
  request of every translated conversation, so treat those logs as private.

These are known properties rather than vulnerabilities:

- **Without `PROXY_API_KEY`, anyone who can reach the port can use the
  configured upstreams.** By default the port is published on all addresses, so
  set `PROXY_API_KEY` unless the network is trusted.
- **The proxy itself speaks plain HTTP.** Put a TLS-terminating reverse proxy in
  front of it when clients connect over a network.
- **`SSL_VERIFY=false`** turns off certificate checks for the default upstream
  and is meant for debugging only.
