ARG BUILD_FROM
FROM ${BUILD_FROM}

# curl and jq (also in the base image) read the relay path from Home Assistant.
RUN apk add --no-cache curl jq nginx

COPY nginx.conf.template /etc/aria-proxy/nginx.conf.template
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]
