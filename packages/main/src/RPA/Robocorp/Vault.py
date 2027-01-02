import base64
import binascii
import collections
import copy
import json
import logging
import os
import re
import shutil
import subprocess
import traceback
from abc import abstractmethod, ABCMeta
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit

import requests
import yaml
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from robot.libraries.BuiltIn import BuiltIn, RobotNotRunningError

from RPA.core.helpers import import_by_name, required_env
from .utils import url_join, resolve_path


class RobocorpVaultError(RuntimeError):
    """Raised when there's problem with reading from Robocorp Vault."""


class BitwardenVaultError(RuntimeError):
    """Raised when there's a problem with reading from Bitwarden."""


class BitwardenCLINotFoundError(BitwardenVaultError):
    """Raised when the Bitwarden command-line tool ``bw`` isn't installed."""


class BitwardenVaultLockedError(BitwardenVaultError):
    """Raised when the Bitwarden vault is locked and can't be unlocked."""


class BitwardenItemNotFoundError(BitwardenVaultError):
    """Raised when there's no item with the given name or ID in Bitwarden."""


class Secret(collections.abc.Mapping):
    """Container for a secret with name, description, and
    multiple key-value pairs. Immutable and avoids logging
    internal values when possible.

    :param name:        Name of secret
    :param description: Human-friendly description for secret
    :param values:      Dictionary of key-value pairs stored in secret
    """

    def __init__(self, name, description, values):
        self._name = name
        self._desc = description
        self._dict = collections.OrderedDict(**values)

    @property
    def name(self):
        return self._name

    @property
    def description(self):
        return self._desc

    def update(self, kvpairs):
        self._dict.update(kvpairs)

    def __getitem__(self, key):
        return self._dict[key]

    def __setitem__(self, key, value):
        self._dict[key] = value

    def __contains__(self, key):
        return key in self._dict

    def __iter__(self):
        return iter(self._dict)

    def __len__(self):
        return len(self._dict)

    def __repr__(self):
        return "Secret(name={name}, keys=[{keys}])".format(
            name=self.name, keys=", ".join(str(key) for key in self.keys())
        )


class BaseSecretManager(metaclass=ABCMeta):
    """Abstract class for secrets management. Should be used as a
    base-class for any adapter implementation.
    """

    @abstractmethod
    def get_secret(self, secret_name):
        """Return ``Secret`` object with given name."""

    @abstractmethod
    def set_secret(self, secret: Secret):
        """Set a secret with a new value."""


class FileSecrets(BaseSecretManager):
    """Adapter for secrets stored in a database file. Supports only
    plaintext secrets, and should be used mainly for debugging.

    The path to the secrets file can be set with the
    environment variable ``RPA_SECRET_FILE``, or as
    an argument to the library.

    The format of the secrets file should be one of the following:

    .. code-block:: JSON

      {
        "name1": {
          "key1": "value1",
          "key2": "value2"
        },
        "name2": {
          "key1": "value1"
        }
      }

    OR

    .. code-block:: YAML

      name1:
        key1: value1
        key2: value2
      name2:
        key1: value1
    """

    SERIALIZERS = {
        ".json": (json.load, json.dump),
        ".yaml": (yaml.full_load, yaml.dump),
    }

    def __init__(self, secret_file="secrets.json"):
        self.logger = logging.getLogger(__name__)

        path = required_env("RPA_SECRET_FILE", secret_file)
        self.logger.info("Resolving path: %s", path)
        self.path = resolve_path(path)

        extension = self.path.suffix
        serializer = self.SERIALIZERS.get(extension)
        # NOTE(cmin764): This will raise instead of returning an empty secrets object
        #  because it is wrong starting from the "env.json" configuration level.
        if not serializer:
            raise ValueError(
                f"Not supported local vault secrets file extension {extension!r}"
            )
        self._loader, self._dumper = serializer

        self.data = self.load()

    def load(self):
        """Load secrets file."""
        try:
            with open(self.path, encoding="utf-8") as fd:
                data = self._loader(fd)

            if not isinstance(data, dict):
                raise ValueError("Invalid content format")

            return data
        except (IOError, ValueError) as err:
            self.logger.error("Failed to load secrets file: %s", err)
            return {}

    def save(self):
        """Save the secrets content to disk."""
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                if not isinstance(self.data, dict):
                    raise ValueError("Invalid content format")
                self._dumper(self.data, f, indent=4)
        except (IOError, ValueError) as err:
            self.logger.error("Failed to save secrets file: %s", err)

    def get_secret(self, secret_name):
        """Get secret defined with given name from file.

        :param secret_name: Name of secret to fetch
        :returns:           Secret object
        :raises KeyError:   No secret with given name
        """
        values = self.data.get(secret_name)
        if values is None:
            raise KeyError(f"Undefined secret: {secret_name}")

        return Secret(secret_name, "", values)

    def set_secret(self, secret: Secret) -> None:
        """Set the secret value in the local Vault
        with the given ``Secret`` object.

        :param secret:                 A ``Secret`` object.
        :raises IOError, ValueError:   Writing the local vault failed.
        """
        self.data[secret.name] = dict(secret)
        self.save()


def _raise_invalid_configuration():
    missing_env_vars = [
        var
        for var in ["RC_API_SECRET_HOST", "RC_API_SECRET_TOKEN", "RC_WORKSPACE_ID"]
        if not os.getenv(var)
    ]
    if missing_env_vars:  # Only proceed if there are missing variables.
        missing_vars_str = ", ".join(missing_env_vars)

        error_message = (
            "Configuration Error: Missing required environment variable(s):"
            f" {missing_vars_str}.\n\n"
            "To connect to the Robocorp Control Room, these variables are essential. "
            "Please verify your configuration to ensure that all required environment"
            " variables are set.\n\n"
            "For local runs, configure these variables in your 'devdata/env.json'"
            " file.\n\n"
            "Consult the 'Configure file vault support' section in the documentation"
            " for step-by-step setup instructions:\n"
            "https://robocorp.com/docs-robot-framework/development-guide/"
            "variables-and-secrets/vault\n\n"
            "When running from the Control Room, these variables should be "
            "configured automatically.\n"
            "If running with Robocorp Visual Studio Code extension, ensure that"
            " the project is linked to Control Room:\n"
            "https://robocorp.com/docs-robot-framework/developer-tools/visual-studio-code/"
            "extension-features#linking-to-control-room"
        )

        raise KeyError(error_message)


class RobocorpVault(BaseSecretManager):
    """Adapter for secrets stored in Robocorp Vault.

    The following environment variables should exist:

    - RC_API_SECRET_HOST:   URL to Robocorp Secrets API
    - RC_API_SECRET_TOKEN:  API token with access to Robocorp Secrets API
    - RC_WORKSPACE_ID:      Robocorp Workspace ID

    If the robot run is started from the Robocorp Control Room these environment
    variables will be configured automatically.
    """

    ENCRYPTION_SCHEME = "robocloud-vault-transit-v2"

    def __init__(self, *args, **kwargs):
        # pylint: disable=unused-argument
        self.logger = logging.getLogger(__name__)
        # Environment variables set by runner
        try:
            self._host = required_env("RC_API_SECRET_HOST")
            self._token = required_env("RC_API_SECRET_TOKEN")
            self._workspace = required_env("RC_WORKSPACE_ID")
        except KeyError:
            _raise_invalid_configuration()
        # Generated lazily on request
        self.__private_key = None
        self.__public_bytes = None

    @property
    def headers(self):
        """Default request headers."""
        return {"Authorization": f"Bearer {self._token}"}

    @property
    def params(self):
        """Default request parameters."""
        return {
            "encryptionScheme": self.ENCRYPTION_SCHEME,
            "publicKey": self._public_bytes,
        }

    @property
    def _private_key(self):
        """Cryptography private key object."""
        if self.__private_key is None:
            self.__private_key = rsa.generate_private_key(
                public_exponent=65537, key_size=4096, backend=default_backend()
            )

        return self.__private_key

    @property
    def _public_bytes(self):
        """Serialized public key bytes."""
        if self.__public_bytes is None:
            self.__public_bytes = base64.b64encode(
                self._private_key.public_key().public_bytes(
                    encoding=serialization.Encoding.DER,
                    format=serialization.PublicFormat.SubjectPublicKeyInfo,
                )
            )

        return self.__public_bytes

    def create_secret_url(self, name):
        """Create a URL for a specific secret."""
        return url_join(
            self._host, "secrets-v1", "workspaces", self._workspace, "secrets", name
        )

    def create_public_key_url(self):
        """Create a URL for encryption public key."""
        return url_join(
            self._host,
            "secrets-v1",
            "workspaces",
            self._workspace,
            "secrets",
            "publicKey",
        )

    def get_secret(self, secret_name):
        """Get secret defined with given name from Robocorp Vault.

        :param secret_name:         Name of secret to fetch
        :returns:                   Secret object
        :raises RobocorpVaultError: Error with API request or response payload
        """
        url = self.create_secret_url(secret_name)

        try:
            response = requests.get(  # pylint: disable=missing-timeout
                url, headers=self.headers, params=self.params
            )
            response.raise_for_status()

            payload = response.json()
            payload = self._decrypt_payload(payload)
        except InvalidTag as exc:
            self.logger.debug(traceback.format_exc())
            raise RobocorpVaultError("Failed to validate authentication tag") from exc
        except RecursionError as exc:
            message = (
                "Infinite recursion detected due to SSL patching bug, please"
                " remove `truststore` from your dependencies file and opt in for `uv`"
                " instead of `pip`"
            )
            raise RobocorpVaultError(message) from exc
        except Exception as exc:
            self.logger.debug(traceback.format_exc())
            raise RobocorpVaultError from exc

        return Secret(payload["name"], payload["description"], payload["values"])

    def _decrypt_payload(self, payload):
        payload = copy.deepcopy(payload)

        fields = payload.pop("encryption", None)
        if fields is None:
            raise KeyError("Missing encryption fields from response")

        scheme = fields["encryptionScheme"]
        if scheme != self.ENCRYPTION_SCHEME:
            raise ValueError(f"Unexpected encryption scheme: {scheme}")

        aes_enc = base64.b64decode(fields["encryptedAES"])
        aes_tag = base64.b64decode(fields["authTag"])
        aes_iv = base64.b64decode(fields["iv"])

        # Decrypt AES key using our private key
        aes_key = self._private_key.decrypt(
            aes_enc,
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )

        # Decrypt actual value using decrypted AES key
        ciphertext = base64.b64decode(payload.pop("value")) + aes_tag
        data = AESGCM(aes_key).decrypt(binascii.hexlify(aes_iv), ciphertext, b"")
        payload["values"] = json.loads(data)

        return payload

    def set_secret(self, secret: Secret) -> None:
        """Set the secret value in the Vault. Note that the secret possibly
        consists of multiple key-value pairs, which will all be overwritten
        with the values given here. So don't try to update only one item
        of the secret, update all of them.

        :param secret: A ``Secret`` object
        """
        value, aes_iv, aes_key, aes_tag = self._encrypt_secret_value_with_aes(secret)
        pub_key = self.get_publickey()
        aes_enc = self._encrypt_aes_key_with_public_rsa(aes_key, pub_key)

        payload = {
            "description": secret.description,
            "encryption": {
                "authTag": aes_tag.decode(),
                "encryptedAES": aes_enc.decode(),
                "encryptionScheme": self.ENCRYPTION_SCHEME,
                "iv": aes_iv.decode(),
            },
            "name": secret.name,
            "value": value.decode(),
        }

        url = self.create_secret_url(secret.name)
        try:
            response = requests.put(  # pylint: disable=missing-timeout
                url, headers=self.headers, json=payload
            )
            response.raise_for_status()
        except Exception as e:
            self.logger.debug(traceback.format_exc())
            if response.status_code == 403:
                raise RobocorpVaultError(
                    "Failed to set secret value. Does your token have write access?"
                ) from e
            raise RobocorpVaultError("Failed to set secret value.") from e

    def get_publickey(self) -> bytes:
        """Get the public key for AES encryption with the existing token."""
        url = self.create_public_key_url()
        try:
            response = requests.get(  # pylint: disable=missing-timeout
                url, headers=self.headers
            )
            response.raise_for_status()
        except Exception as e:
            self.logger.debug(traceback.format_exc())
            raise RobocorpVaultError(
                "Failed to fetch public key. Is your token valid?"
            ) from e

        return response.content

    @staticmethod
    def _encrypt_secret_value_with_aes(
        secret: Secret,
    ) -> Tuple[bytes, bytes, bytes, bytes]:
        def generate_aes_key() -> Tuple[bytes, bytes]:
            aes_key = AESGCM.generate_key(bit_length=256)
            aes_iv = os.urandom(16)
            return aes_key, aes_iv

        def split_auth_tag_from_encrypted_value(
            encrypted_value: bytes,
        ) -> Tuple[bytes, bytes]:
            """AES auth tag is the last 16 bytes of the AES encrypted value.
            Split the tag from the value, as that is required for the API.
            """
            aes_tag = encrypted_value[-16:]
            trimmed_encrypted_value = encrypted_value[:-16]
            return trimmed_encrypted_value, aes_tag

        value = json.dumps(dict(secret)).encode()

        aes_key, aes_iv = generate_aes_key()
        encrypted_value = AESGCM(aes_key).encrypt(aes_iv, value, b"")
        encrypted_value, aes_tag = split_auth_tag_from_encrypted_value(encrypted_value)

        return (
            base64.b64encode(encrypted_value),
            base64.b64encode(aes_iv),
            aes_key,
            base64.b64encode(aes_tag),
        )

    @staticmethod
    def _encrypt_aes_key_with_public_rsa(aes_key: bytes, public_rsa: bytes) -> bytes:
        pub_decoded = base64.b64decode(public_rsa)
        public_key = serialization.load_der_public_key(pub_decoded)

        aes_enc = public_key.encrypt(
            aes_key,
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )

        return base64.b64encode(aes_enc)


class BitwardenVault(BaseSecretManager):
    """Read-only adapter for secrets stored in Bitwarden, or in a self-hosted
    server compatible with it. ``Bitwarden`` is a shorter name for this class.

    Requires the official `Bitwarden CLI`_, i.e. the command ``bw``, in ``PATH``.

    The vault is opened with the following environment variables, which are the
    ones the CLI itself documents:

    - BW_CLIENTID, BW_CLIENTSECRET: Personal API key, needed if the CLI is not
                                    logged in already
    - BW_PASSWORD:                  Master password, needed if the vault is locked
    - BW_SESSION:                   Session key of an already unlocked vault, can
                                    be used instead of the master password

    They can't be given as arguments, because Robot Framework writes library
    arguments to its log.

    These are optional, and can be given as arguments as well:

    - RPA_BITWARDEN_SERVER_URL:      URL of a self-hosted server
    - RPA_BITWARDEN_ORGANIZATION_ID: Use only the items of this organization
    - RPA_BITWARDEN_COLLECTION_ID:   Use only the items of this collection

    The vault is synced once, when the first secret is read. See the documentation
    of ``Vault`` for what to take into account when using this.

    .. _Bitwarden CLI: https://bitwarden.com/help/cli/
    """

    CREDENTIALS = ("BW_CLIENTID", "BW_CLIENTSECRET", "BW_PASSWORD")
    # These would change the output or the exit code of the CLI
    OUTPUT_OPTIONS = ("BW_CLEANEXIT", "BW_QUIET", "BW_RAW", "BW_RESPONSE")
    DEFAULT_SERVER = "https://bitwarden.com"
    # The URL is a command-line argument, and with an npm-installed CLI on Windows it
    # goes through ``cmd.exe``. Everything that is special there is left out.
    SERVER_CHARACTERS = re.compile(r"[A-Za-z0-9._~:/\[\]-]+")
    LINKED_FIELD = 3
    TIMEOUT = 120  # seconds, for a single CLI command

    def __init__(
        self,
        server_url: Optional[str] = None,
        organization_id: Optional[str] = None,
        collection_id: Optional[str] = None,
    ):
        self.logger = logging.getLogger(__name__)
        self._server_url = required_env("RPA_BITWARDEN_SERVER_URL", server_url)
        self._organization_id = required_env(
            "RPA_BITWARDEN_ORGANIZATION_ID", organization_id
        )
        self._collection_id = required_env("RPA_BITWARDEN_COLLECTION_ID", collection_id)
        self._session = None
        self._is_open = False

    def get_secret(self, secret_name):
        """Get the item with given name or ID from Bitwarden.

        The secret contains the ``username`` and ``password`` of the item, if it
        has them, and all of its custom fields.

        :param secret_name:                 Name or ID of the item, the name has to
                                            match exactly
        :returns:                           Secret object
        :raises BitwardenCLINotFoundError:  The command ``bw`` is not installed
        :raises BitwardenVaultLockedError:  The vault is locked
        :raises BitwardenItemNotFoundError: No item with given name or ID
        :raises BitwardenVaultError:        Any other error, e.g. a failed login or
                                            many items with the same name
        """
        if not self._is_open:
            self._open()

        # NOTE: The search of the CLI also finds partial matches, and matches in
        #  other fields. Because of that the items are compared here, which also
        #  keeps the name out of the command line.
        items = [
            item
            for item in self._run_json(list, "list", "items")
            if secret_name in (item.get("id"), item.get("name"))
            and self._is_included(item)
        ]
        if not items:
            raise BitwardenItemNotFoundError(
                f"No item with name or ID {secret_name!r} in Bitwarden"
            )
        if len(items) > 1:
            ids = ", ".join(str(item.get("id")) for item in items)
            raise BitwardenVaultError(
                f"Multiple items with name {secret_name!r} in Bitwarden,"
                f" use one of these IDs instead: {ids}"
            )

        return Secret(items[0]["name"], "", self._to_values(items[0]))

    def set_secret(self, secret: Secret) -> None:
        """Not supported, secrets can only be read from Bitwarden.

        :param secret:               A ``Secret`` object
        :raises NotImplementedError: Always
        """
        raise NotImplementedError("Secrets in Bitwarden are read-only")

    def _is_included(self, item: Dict[str, Any]) -> bool:
        # NOTE: The CLI has filters for these, but it returns the items which match
        #  any of the filters instead of all of them.
        organization, collection = self._organization_id, self._collection_id
        if organization and item.get("organizationId") != organization:
            return False
        if collection and collection not in (item.get("collectionIds") or []):
            return False
        return True

    def _to_values(self, item: Dict[str, Any]) -> Dict[str, str]:
        values = {}
        for field in item.get("fields") or []:
            # Linked fields only refer to the username or password
            if field.get("name") and field.get("type") != self.LINKED_FIELD:
                values[field["name"]] = field.get("value") or ""

        login = item.get("login") or {}
        for key in ("username", "password"):
            if login.get(key) is not None:
                values[key] = login[key]

        return values

    def _open(self):
        """Log in, unlock, and sync the vault, as needed."""
        if self._server_url and not self._is_valid_url(self._server_url):
            # The value is not included, because there can be credentials in it
            raise BitwardenVaultError(
                "Invalid Bitwarden server URL, it has to start with http:// or"
                " https://, have a host, and have no spaces or special characters"
            )

        self._session = os.getenv("BW_SESSION")
        status = self._run_json(dict, "status")
        state = status.get("status")

        if self._server_url:
            server = self._clean_url(self._server_url)
            current = self._clean_url(status.get("serverUrl"))
            if server != current:
                if state != "unauthenticated":
                    raise BitwardenVaultError(
                        f"Bitwarden CLI is logged in to {current} instead of {server},"
                        " log out with `bw logout` first"
                    )
                self._run("config", "server", server)

        if state == "unauthenticated":
            if not (os.getenv("BW_CLIENTID") and os.getenv("BW_CLIENTSECRET")):
                raise BitwardenVaultError(
                    "Bitwarden CLI is not logged in, set the environment variables"
                    " BW_CLIENTID and BW_CLIENTSECRET, or log in with `bw login`"
                )
            self._run(
                "login", "--apikey", credentials=("BW_CLIENTID", "BW_CLIENTSECRET")
            )
            state = "locked"

        if state != "unlocked":
            if not os.getenv("BW_PASSWORD"):
                raise BitwardenVaultLockedError(
                    "Bitwarden vault is locked, set the environment variable"
                    " BW_PASSWORD, or BW_SESSION with a valid session key"
                )
            self._session = self._run(
                "unlock",
                "--passwordenv",
                "BW_PASSWORD",
                "--raw",
                credentials=("BW_PASSWORD",),
            ).strip()

        self._run("sync")
        self._is_open = True

    def _is_valid_url(self, url: str) -> bool:
        # NOTE: Checked first, because `urlsplit` ignores some of the whitespace
        if not self.SERVER_CHARACTERS.fullmatch(url):
            return False
        try:
            parts = urlsplit(url)
            _ = parts.port  # Raises an error if it's not valid
        except ValueError:
            return False
        return parts.scheme in ("http", "https") and bool(parts.hostname)

    def _clean_url(self, url: Optional[str]) -> str:
        url = (url or self.DEFAULT_SERVER).rstrip("/")
        return self.DEFAULT_SERVER if url == "https://vault.bitwarden.com" else url

    def _run_json(self, expected: type, *args: str) -> Any:
        output = self._run(*args)
        try:
            content = json.loads(output)
        except ValueError:
            content = None

        # NOTE: Raised outside of the handler, because the original exception
        #  includes the whole output, i.e. secrets.
        if not isinstance(content, expected):
            raise BitwardenVaultError(f"Unexpected output from `bw {' '.join(args)}`")
        return content

    def _run(self, *args: str, credentials: Tuple[str, ...] = ()) -> str:
        """Run a CLI command and return its output.

        Secrets are passed in the environment, because command lines are visible
        to other users of the machine. Each command gets only those it needs.
        """
        executable = shutil.which("bw")
        if executable is None:
            raise BitwardenCLINotFoundError(
                "Bitwarden CLI is not installed, the command `bw` was not found in"
                " PATH. See https://bitwarden.com/help/cli/"
            )

        env = dict(os.environ, BW_NOINTERACTION="true")
        for name in self.CREDENTIALS + self.OUTPUT_OPTIONS:
            if name not in credentials:
                env.pop(name, None)
        if self._session:
            env["BW_SESSION"] = self._session

        try:
            result = subprocess.run(
                [executable, *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=env,
                encoding="utf-8",
                errors="replace",
                timeout=self.TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            result = None

        command = f"`bw {args[0]}`"
        if result is None:  # Raised here for the same reason as in `_run_json`
            raise BitwardenVaultError(
                f"Bitwarden CLI command {command} took over {self.TIMEOUT} seconds"
            )
        if result.returncode == 0:
            return result.stdout

        if "vault is locked" in result.stderr.lower():
            self._is_open = False
            raise BitwardenVaultLockedError("Bitwarden vault is locked")

        # The actual message comes last, there can be a stack trace before it
        lines = result.stderr.strip().splitlines() or [f"exit code {result.returncode}"]
        details = lines[-1]
        for secret in [self._session, *map(os.getenv, self.CREDENTIALS)]:
            if secret:
                details = details.replace(secret, "***")
        raise BitwardenVaultError(f"Bitwarden CLI command {command} failed: {details}")


# Shorter name for ``RPA_SECRET_MANAGER`` and ``default_adapter``
Bitwarden = BitwardenVault


class Vault:
    """`Vault` is a library for interacting with secrets stored in the `Robocorp
    Control Room Vault`_ (by default), file-based secrets, or `Bitwarden`_, which
    can be taken into use by setting some environment variables.

    Robocorp Vault relies on environment variables, which are normally set
    automatically by the Robocorp Work Agent or Assistant when a run is
    initialized by the Robocorp Control Room. When developing robots locally
    in VSCode, you can use the `Robocorp Code Extension`_ to set these
    variables automatically as well.

    Alternatively, you may set these environment variable manually using
    `rcc`_ or directly in some other fashion. The specific variables which
    must exist are:

    - ``RC_API_SECRET_HOST``: URL to Robocorp Vault API
    - ``RC_API_SECRET_TOKEN``: API Token for Robocorp Vault API
    - ``RC_WORKSPACE_ID``: Control Room Workspace ID

    .. _Robocorp Control Room Vault: https://robocorp.com/docs-robot-framework/development-guide/variables-and-secrets/vault
    .. _Robocorp Code Extension: https://sema4.ai/docs/automation/visual-studio-code/extension-features#connecting-to-control-room-vault
    .. _rcc: https://robocorp.com/docs/rcc/workflow

    File-based secrets can be set by defining two environment variables.

    - ``RPA_SECRET_MANAGER``: RPA.Robocorp.Vault.FileSecrets
    - ``RPA_SECRET_FILE``: Absolute path to the secrets database file

    Example content of local secrets file:

    .. code-block:: json

        {
            "swaglabs": {
                "username": "standard_user",
                "password": "secret_sauce"
            }
        }

    OR

    .. code-block:: YAML

        swaglabs:
            username: standard_user
            password: secret_sauce

    Secrets can be read from Bitwarden, or from a self-hosted server compatible
    with it, if the official `Bitwarden CLI`_ is installed. A secret is an item
    in the vault, found by its exact name or ID, and it contains the username,
    the password, and the custom fields of the item. Secrets in Bitwarden can't be
    modified with this library.

    - ``RPA_SECRET_MANAGER``: Bitwarden
    - ``BW_CLIENTID`` and ``BW_CLIENTSECRET``: Personal API key, not needed if the
      CLI is already logged in
    - ``BW_PASSWORD``: Master password, not needed if ``BW_SESSION`` has the session
      key of an unlocked vault
    - ``RPA_BITWARDEN_SERVER_URL``: URL of a self-hosted server (optional)
    - ``RPA_BITWARDEN_ORGANIZATION_ID``: Use only the items of this organization
      (optional)
    - ``RPA_BITWARDEN_COLLECTION_ID``: Use only the items of this collection
      (optional)

    Some things to take into account when using Bitwarden:

    - The CLI stays logged in on the machine after the run, and if a server URL is
      given, it's saved in the settings of the CLI. This matters especially on a
      shared machine, where you can run ``bw logout`` afterwards.
    - Each ``Get Secret`` lists all items the account can access, and the CLI decrypts
      all of them. For a large vault, use the API key of an account which has access
      only to what the robot needs, e.g. to one collection. The organization and
      collection IDs above only limit which of the items can be found.
    - If an item has a custom field called ``username`` or ``password``, the username
      or password of the login is used instead of it.

    .. _Bitwarden: https://bitwarden.com/
    .. _Bitwarden CLI: https://bitwarden.com/help/cli/

    **Examples of Using Secrets in a Robot**

    **Robot Framework**

    .. code-block:: robotframework

        *** Settings ***
        Library    Collections
        Library    RPA.Robocorp.Vault

        *** Tasks ***
        Reading secrets
            ${secret}=    Get Secret  swaglabs
            Log Many      ${secret}

        Modifying secrets
            ${secret}=          Get Secret      swaglabs
            ${level}=           Set Log Level   NONE
            Set To Dictionary   ${secret}       username    nobody
            Set Log Level       ${level}
            Set Secret          ${secret}


    **Python**

    .. code-block:: python

        from RPA.Robocorp.Vault import Vault

        VAULT = Vault()

        def reading_secrets():
            print(f"My secrets: {VAULT.get_secret('swaglabs')}")

        def modifying_secrets():
            secret = VAULT.get_secret("swaglabs")
            secret["username"] = "nobody"
            VAULT.set_secret(secret)

    """  # noqa: E501

    ROBOT_LIBRARY_SCOPE = "GLOBAL"
    ROBOT_LIBRARY_DOC_FORMAT = "REST"

    def __init__(self, *args, **kwargs):
        """The selected adapter can be set with the environment variable
        ``RPA_SECRET_MANAGER``, or the keyword argument ``default_adapter``.
        Defaults to Robocorp Vault if not defined.

        All other library arguments are passed to the adapter.

        :param default_adapter: Override default secret adapter
        """
        self.logger = logging.getLogger(__name__)

        default = kwargs.pop("default_adapter", RobocorpVault)
        adapter = required_env("RPA_SECRET_MANAGER", default)

        self._adapter_factory = self._create_factory(adapter, args, kwargs)
        self._adapter = None

        try:
            BuiltIn().import_library("RPA.RobotLogListener")
        except RobotNotRunningError:
            pass

    @property
    def adapter(self):
        if self._adapter is None:
            self._adapter = self._adapter_factory()

        return self._adapter

    def _create_factory(self, adapter, args, kwargs):
        if isinstance(adapter, str):
            adapter = import_by_name(adapter, __name__)

        if not issubclass(adapter, BaseSecretManager):
            raise ValueError(
                f"Adapter '{adapter}' does not inherit from BaseSecretManager"
            )

        def factory():
            return adapter(*args, **kwargs)

        return factory

    def get_secret(self, secret_name: str) -> Secret:
        """Read a secret from the configured source, e.g. Robocorp Vault,
        and return it as a ``Secret`` object.

        :param secret_name: Name of secret
        """
        return self.adapter.get_secret(secret_name)

    def set_secret(self, secret: Secret) -> None:
        """Overwrite an existing secret with new values.

        Note: Only allows modifying existing secrets, and replaces
              all values contained within it.

        :param secret: Secret as a ``Secret`` object, from e.g. ``Get Secret``
        """
        self.adapter.set_secret(secret)
