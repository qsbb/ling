# Standalone single-instance maintenance. The application never receives the socket.
FROM docker:29.9.3-cli AS dockercli
FROM python:3.13-alpine3.24
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/ /usr/local/libexec/docker/cli-plugins/
RUN apk add --no-cache bash coreutils findutils tar git ca-certificates \
 && docker compose version && git --version
WORKDIR /opt/ling
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/opt/ling:/opt/ling/src HOME=/tmp/home
COPY ling ./ling
COPY deploy/maintenance/*.py deploy/maintenance/
COPY deploy/backup/*.py deploy/backup/backup.sh deploy/backup/restore_drill.sh deploy/backup/managed.sh deploy/backup/
COPY deploy/cli/ling.py deploy/cli/
COPY deploy/compose.yaml deploy/compose.image.yaml deploy/Dockerfile.api deploy/web_manifest.py deploy/releases.json deploy/update-notes.json deploy/
COPY deploy/update/*.py deploy/update/upgrade-*.json deploy/update/git_protocol deploy/update/Dockerfile.git-web deploy/update/
COPY deploy/updater/*.py deploy/updater/
COPY deploy/release/*.py deploy/release/
COPY src/ling/__init__.py src/ling/backup_restore.py src/ling/
COPY src/ling/updates/*.py src/ling/updates/
RUN python3 -B -m deploy.maintenance.service check
USER 10002:10002
ENTRYPOINT ["python3","-B","-m","deploy.maintenance.service"]
CMD ["check"]
