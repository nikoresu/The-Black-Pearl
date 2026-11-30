import glob
import os
import requests
import shutil
import sys

from datetime import date
from dotenv import load_dotenv

from drive_backup import get_service, find_or_create_folder_by_path, upload_file

# Not supported (yet): Jellyseerr, qBittorrent, Bazarr
SUPPORTED_SERVICES = ["prowlarr", "radarr", "sonarr", "jellyfin"]


class Service:
    def __init__(self, name: str, host: str, api_key: str):
        self.name = name
        self.host = host
        self.api_key = api_key
        self.backup_path = ""
        self.backup_name = ""

    def __str__(self):
        return f"{self.name}: {self.host} - path: {self.backup_path}"


# Pick a CA bundle that trusts the certificates used by the services.
# Python from Homebrew ships its own bundle (certifi), which does not include
# local CAs such as the one mkcert installs, so fall back to the OS store.
def get_ca_bundle():
    candidates = [
        os.getenv("BACKUP_CA_BUNDLE"),
        os.getenv("REQUESTS_CA_BUNDLE"),
        "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",  # Fedora/RHEL
        "/etc/ssl/certs/ca-certificates.crt",                 # Debian/Arch
    ]
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            return candidate
    return True


# Services sit behind a TLS reverse proxy that redirects http -> https.
def build_url(host: str, path: str) -> str:
    if host.startswith(("http://", "https://")):
        base = host.rstrip("/")
    else:
        scheme = os.getenv("BACKUP_SCHEME", "https")
        base = f"{scheme}://{host}"
    return f"{base}{path}"


# Host directory that holds a service's data. Usually the service name, but
# instances may use a different folder (e.g. anime_sonarr -> sonarr-anime).
def get_service_data_dir(name: str, api_key: str | None = None) -> str:
    config_root = os.getenv("CONFIG_PATH", "")
    override = os.getenv(name.upper() + "_DATA_DIR")
    if override:
        return override

    for candidate in (name, name.replace("_", "-")):
        if os.path.isdir(os.path.join(config_root, candidate)):
            return candidate

    # Last resort: match the API key stored in each service's config.xml.
    if api_key:
        for config_file in glob.glob(os.path.join(config_root, "*", "config", "config.xml")):
            try:
                with open(config_file) as f:
                    contents = f.read()
            except OSError:
                continue
            if f"<ApiKey>{api_key}</ApiKey>" in contents:
                # <root>/<service>/config/config.xml -> <service>
                return os.path.basename(os.path.dirname(os.path.dirname(config_file)))

    return name


# Get config path
def get_backuper_dir() -> str:
    config_root = os.environ.get("CONFIG_PATH")
    if not config_root:
        # Fall back to XDG or user config if CONFIG_PATH not set.
        config_root = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")

    backuper_dir = os.path.join(config_root, "backuper")
    os.makedirs(backuper_dir, exist_ok=True)

    return backuper_dir


# Get hosts and api keys from services
def define_services() -> list[Service]:
    load_dotenv()
    service_names = os.getenv("SERVICES").split(",")

    service_objects = []

    for listedService in service_names:
        name = listedService
        api_key = os.getenv(name.upper() + "_APIKEY")
        host = os.getenv(name.upper() + "_HOST")

        # No special host, use general
        if host is None or not host.strip():
            print(f"No host given for {name} service")
            sys.exit(1)

        service_objects.append(Service(name, host, api_key))

    return service_objects


# Get backup paths depending on the service type
def get_backups(service_list: list[Service]):
    verify = get_ca_bundle()

    for serviceObject in service_list:
        url = ""
        headers = {
            "Accept": "application/json"
        }

        match serviceObject.name:
            case name if "prowlarr" in name:
                url = build_url(serviceObject.host, "/api/v1/system/backup")
                headers["X-Api-Key"] = serviceObject.api_key

            case name if "radarr" in name or "sonarr" in name:
                url = build_url(serviceObject.host, "/api/v3/system/backup")
                headers["X-Api-Key"] = serviceObject.api_key

            case name if "jellyfin" in name:
                url = build_url(serviceObject.host, "/Backup")
                # Jellyfin ignores the api_key query parameter on this endpoint.
                headers["Authorization"] = f'MediaBrowser Token="{serviceObject.api_key}"'

            case _:
                print(f"Getting an UNSUPPORTED service... {serviceObject}")
                continue

        response = requests.get(url=url, headers=headers, verify=verify, timeout=60)

        if response.status_code != 200:
            print(f"No backup found for {serviceObject.name} (HTTP {response.status_code})")
            continue

        # Get the latest backup path if present
        body: list[dict] = response.json()
        if not body:
            print(f"No backup found for {serviceObject.name}")
            continue

        # Jellyfin lists oldest first, the arr services newest first, so sort
        # explicitly instead of trusting the order.
        if "jellyfin" in serviceObject.name:
            latest = max(body, key=lambda backup: backup.get("DateCreated", ""))
            """
            Jellyfin does not allow downloading backups from API
            Supported only if jellyfin instance is in the same host that runs this script
            """
            serviceObject.backup_path = latest["Path"].removeprefix("/config/")
            serviceObject.backup_name = os.path.basename(latest["Path"])
        else:
            latest = max(body, key=lambda backup: backup.get("time", ""))
            serviceObject.backup_path = latest["path"]
            serviceObject.backup_name = latest.get("name") or os.path.basename(latest["path"])


# Download backups to the working folder
def download_backups(service_list: list[Service]):
    backuper_dir = get_backuper_dir()
    working_dir = os.path.join(backuper_dir, "working")
    os.makedirs(working_dir, exist_ok=True)

    config_root = os.getenv("CONFIG_PATH")

    for serviceObject in service_list:
        if not serviceObject.backup_path:
            continue

        filename = serviceObject.backup_name or os.path.basename(serviceObject.backup_path)
        # Two instances of the same app can produce identical backup names
        # (e.g. sonarr and sonarr-anime), so keep them in separate folders.
        service_working_dir = os.path.join(working_dir, serviceObject.name)
        os.makedirs(service_working_dir, exist_ok=True)
        dest = os.path.join(service_working_dir, filename)

        # Locate the file on the host. The arr APIs only expose the backup
        # list, not a download endpoint, and their reported path (/backup/...)
        # is a container path.
        source = None
        if config_root:
            if "jellyfin" in serviceObject.name:
                source = os.path.join(
                    config_root, get_service_data_dir(serviceObject.name), serviceObject.backup_path
                )
            else:
                data_dir = get_service_data_dir(serviceObject.name, serviceObject.api_key)
                matches = glob.glob(
                    os.path.join(
                        config_root,
                        data_dir,
                        "config",
                        "Backups",
                        "**",
                        filename,
                    ),
                    recursive=True,
                )
                source = matches[0] if matches else None

        if source and os.path.exists(source):
            shutil.copy2(source, dest)
            print(f"Copied backup for {serviceObject.name}: {dest}")
            continue

        # Download from service API when it exposes a real URL
        if serviceObject.backup_path.startswith("http"):
            with requests.get(serviceObject.backup_path, stream=True, verify=get_ca_bundle()) as r:
                r.raise_for_status()
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(8192):
                        f.write(chunk)

            print(f"Downloaded backup for {serviceObject.name}: {dest}")
        else:
            print(f"Could not find backup file for {serviceObject.name}: {serviceObject.backup_path}")


# Zip all backups
def zip_working_dir() -> str | None:
    backuper_dir = get_backuper_dir()
    working_dir = os.path.join(backuper_dir, "working")
    timestamp = date.today().isoformat()

    if not os.path.isdir(working_dir) or not os.listdir(working_dir):
        print("No backups downloaded, nothing to zip")
        return None

    filename = os.path.join(backuper_dir, f"arr-data-{timestamp}")

    shutil.make_archive(filename, 'zip', working_dir)

    print(f"Working folder zipped into {filename}.zip")

    try:
        shutil.rmtree(working_dir)
        print(f"Deleted working folder")
    except OSError as e:
        print(f"Error deleting {working_dir}: {e.strerror}")

    return f"{filename}.zip"

# Upload to Google Drive - Might add other strategies later
def upload_to_drive(file: str):
    folder_path = os.getenv("GDRIVE_FOLDER_PATH", "Backups/arr")

    try:
        drive_service = get_service()
        parent_id = find_or_create_folder_by_path(drive_service, folder_path)
        file_id = upload_file(drive_service, file, parent_id)
        print(f"Uploaded to Google Drive: {file_id} ({file})")
    except Exception as e:
        print(f"Upload failed: {e}")

def clean_local(zip_file: str):
    # Remove local zip file after upload
    try:
        os.remove(zip_file)
        print(f"Deleted local zip file: {zip_file}")
    except OSError as e:
        print(f"Error deleting zip file {zip_file}: {e.strerror}")


if __name__ == "__main__":
    services = define_services()
    get_backups(services)
    download_backups(services)
    zip_file = zip_working_dir()
    if zip_file:
        upload_to_drive(zip_file)
        clean_local(zip_file)
