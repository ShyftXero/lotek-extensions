# lotek-waiter-collector: interactsh-client behind a small loopback API. See collector.py.
#
# An image of its own: a runner image weighs gigabytes, lives on runner hosts, and has no service entrypoint.
#
# The image tag in lotek-extension.toml and collect.py is a hash of this folder. The host builds an image
# only when its tag is absent, so an edit here without a new tag would never deploy. A test checks the tag.
FROM python:3.13-slim-bookworm@sha256:e7eb637a371cde6969075753238611dfda78dc9eeea4b5790708ebf4f1addee7

ARG INTERACTSH_VERSION=1.4.1
RUN set -eu; \
    case "$(dpkg --print-architecture)" in \
      amd64) arch=amd64; sha=1b7e2f1c2f61b36b8d3ce9857f0f338ad7dba47c32274465c77e868bcbc5eeeb ;; \
      arm64) arch=arm64; sha=53cb19b97fa39ffe152903f61ca0359a2a98b413e9d1d78250d604f0f4308579 ;; \
      *) echo "no interactsh-client build for this architecture" >&2; exit 1 ;; \
    esac; \
    apt-get update; apt-get install -y --no-install-recommends ca-certificates; rm -rf /var/lib/apt/lists/*; \
    cd /tmp; \
    python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], 'client.zip')" \
      "https://github.com/projectdiscovery/interactsh/releases/download/v${INTERACTSH_VERSION}/interactsh-client_${INTERACTSH_VERSION}_linux_${arch}.zip"; \
    echo "${sha}  client.zip" | sha256sum -c -; \
    python -m zipfile -e client.zip client; \
    install -m 0755 client/interactsh-client /usr/local/bin/interactsh-client; \
    rm -rf client client.zip

COPY collector.py /opt/waiter/collector.py
USER nobody
EXPOSE 8080
CMD ["python", "-I", "/opt/waiter/collector.py"]
