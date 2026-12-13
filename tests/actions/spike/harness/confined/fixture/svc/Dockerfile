FROM scratch
COPY svc /svc
RUN ["/svc", "selftest"]
USER 65534:65534
EXPOSE 8080
ENTRYPOINT ["/svc"]
CMD ["serve"]
