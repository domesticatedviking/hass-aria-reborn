ARG BUILD_FROM
FROM ${BUILD_FROM}

RUN apk add --no-cache \
        dnsmasq \
        hostapd \
        iproute2 \
        iw \
        networkmanager-cli \
        nftables \
        iptables \
        python3 \
        util-linux-misc

COPY app /app
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]
