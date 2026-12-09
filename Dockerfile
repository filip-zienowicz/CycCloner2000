FROM ubuntu:26.04
ARG CYC_VERSION=dev
ENV CYC_VERSION=${CYC_VERSION}
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 BACKUP_DIR=/images
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates bash coreutils grep sed gawk findutils procps \
    partclone pigz gdisk parted util-linux mount fdisk \
    ntfs-3g dosfstools exfatprogs rsync e2fsprogs xfsprogs btrfs-progs \
    grub2-common grub-efi-amd64-bin grub-pc-bin efibootmgr os-prober \
    smartmontools udev python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/cyccloner
COPY web/requirements.txt web/requirements.txt
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r web/requirements.txt
COPY cyc-cloner.sh ./cyc-cloner.sh
COPY web ./web
RUN chmod +x cyc-cloner.sh && mkdir -p /data /images
EXPOSE 8080
CMD ["/opt/venv/bin/uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-proxy-headers"]
