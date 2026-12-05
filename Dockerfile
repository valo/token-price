FROM python:3.8

COPY ./requirements.txt /app/requirements.txt

WORKDIR /app

RUN pip install -r requirements.txt

ENV HOME /app

# The ^0.5.16 interfaces need solc 0.5.x. Brownie's legacy downloader uses
# solc-bin.ethereum.org, so install a checksum-pinned binary directly instead.
RUN if [ "$(uname -m)" != x86_64 ]; then \
        echo "Solidity 0.5.17 requires a linux/amd64 build" >&2; exit 1; \
    fi \
    && mkdir -p "$HOME/.solcx" \
    && curl -fsSL --retry 3 --connect-timeout 10 --max-time 120 \
        "https://raw.githubusercontent.com/ethereum/solc-bin/gh-pages/linux-amd64/solc-linux-amd64-v0.5.17+commit.d19bba13" \
        -o "$HOME/.solcx/solc-v0.5.17" \
    && printf '%s  %s\n' \
        c35ce7a4d3ffa5747c178b1e24c8541b2e5d8a82c1db3719eb4433a1f19e16f3 \
        "$HOME/.solcx/solc-v0.5.17" | sha256sum --check - \
    && chmod +x "$HOME/.solcx/solc-v0.5.17"

COPY ./network-config.yaml $HOME/.brownie/network-config.yaml
COPY ./brownie-config.yaml /app
COPY ./contracts /app/contracts
COPY ./interfaces /app/interfaces

RUN brownie compile

COPY . /app

ENTRYPOINT [ "gunicorn" ]

CMD [ "-b", "0.0.0.0:5000", "--worker-tmp-dir", "/dev/shm", "app:app" ]
