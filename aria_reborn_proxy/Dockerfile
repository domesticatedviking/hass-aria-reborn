ARG BUILD_FROM
FROM ${BUILD_FROM}

RUN apk add --no-cache nginx

COPY nginx.conf.template /etc/aria-proxy/nginx.conf.template
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]
