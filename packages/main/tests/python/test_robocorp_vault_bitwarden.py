import json
import logging
import subprocess
from types import SimpleNamespace

import pytest

from RPA.Robocorp import Vault as vault_module
from RPA.Robocorp.Vault import (
    BitwardenCLINotFoundError,
    BitwardenItemNotFoundError,
    BitwardenVault,
    BitwardenVaultError,
    BitwardenVaultLockedError,
    Secret,
    Vault,
)

CLIENT_ID = "user.mock-client-id"
CLIENT_SECRET = "mock-client-secret"
PASSWORD = "mock-master-password"
SESSION = "mock-session-key=="
ITEM_PASSWORD = "mock-item-password"
SECRETS = (CLIENT_SECRET, PASSWORD, SESSION, ITEM_PASSWORD)

ITEMS = [
    {
        "id": "id-swaglabs",
        "organizationId": "org-1",
        "collectionIds": ["col-1"],
        "name": "swaglabs",
        "notes": "mock-notes",
        "fields": [
            {"name": "api_key", "value": "mock-api-key", "type": 1},
            {"name": "enabled", "value": "true", "type": 2},
            {"name": "empty", "value": None, "type": 0},
            {"name": "linked", "value": None, "type": 3, "linkedId": 100},
            {"name": None, "value": "nameless", "type": 0},
            {"name": "password", "value": "not-the-login", "type": 1},
        ],
        "login": {"username": "standard_user", "password": ITEM_PASSWORD},
    },
    {
        "id": "id-partial",
        "organizationId": None,
        "collectionIds": [],
        "name": "swaglabs-old",
        "login": {"username": "swaglabs", "password": None},
    },
    {
        "id": "id-note",
        "organizationId": None,
        "name": "note",
        "fields": [{"name": "username", "value": "from-field", "type": 0}],
    },
    {"id": "id-dup-1", "organizationId": "org-1", "name": "dup", "login": None},
    {
        "id": "id-dup-2",
        "organizationId": "org-2",
        "collectionIds": ["col-1"],
        "name": "dup",
        "login": None,
    },
]


class FakeCLI:
    """Stand-in for the commands of `bw` which the adapter uses."""

    def __init__(self):
        self.status = "unauthenticated"
        self.server = None
        self.items = ITEMS
        self.calls = []
        self.failures = {}

    @property
    def commands(self):
        return [args[0] for args, _ in self.calls]

    def run(self, command, env, **_):
        args = command[1:]
        self.calls.append((args, env))
        if args[0] in self.failures:
            failure = self.failures[args[0]]
            if isinstance(failure, Exception):
                raise failure
            return SimpleNamespace(returncode=1, stdout="", stderr=failure)

        output = getattr(self, f"do_{args[0]}")(args[1:], env)
        if output is None:
            return SimpleNamespace(returncode=1, stdout="", stderr="Vault is locked.")
        return SimpleNamespace(returncode=0, stdout=output, stderr="")

    def is_unlocked(self, env):
        return self.status != "unauthenticated" and env.get("BW_SESSION") == SESSION

    def do_status(self, _, env):
        status = "unlocked" if self.is_unlocked(env) else self.status
        return json.dumps({"serverUrl": self.server, "status": status})

    def do_config(self, args, _):
        assert args[0] == "server"
        self.server = args[1]
        return "Saved setting `config`."

    def do_login(self, args, env):
        assert args == ["--apikey"]
        assert (env["BW_CLIENTID"], env["BW_CLIENTSECRET"]) == (
            CLIENT_ID,
            CLIENT_SECRET,
        )
        self.status = "locked"
        return "You are logged in!"

    def do_unlock(self, args, env):
        assert args == ["--passwordenv", "BW_PASSWORD", "--raw"]
        assert env["BW_PASSWORD"] == PASSWORD
        return SESSION

    def do_sync(self, *_):
        return "Syncing complete."

    def do_list(self, args, env):
        assert args == ["items"]
        return json.dumps(self.items) if self.is_unlocked(env) else None


@pytest.fixture
def cli(monkeypatch):
    for name in (
        "RPA_SECRET_MANAGER",
        "RPA_BITWARDEN_SERVER_URL",
        "RPA_BITWARDEN_ORGANIZATION_ID",
        "RPA_BITWARDEN_COLLECTION_ID",
        "BW_SESSION",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BW_CLIENTID", CLIENT_ID)
    monkeypatch.setenv("BW_CLIENTSECRET", CLIENT_SECRET)
    monkeypatch.setenv("BW_PASSWORD", PASSWORD)

    fake = FakeCLI()
    monkeypatch.setattr(vault_module.shutil, "which", lambda _: "/mock/bw")
    monkeypatch.setattr(vault_module.subprocess, "run", fake.run)
    return fake


def assert_no_secrets(text):
    assert not [secret for secret in SECRETS if secret in text]


@pytest.mark.parametrize("name", ["Bitwarden", "RPA.Robocorp.Vault.BitwardenVault"])
def test_select_with_argument(cli, name):
    library = Vault(default_adapter=name)
    assert isinstance(library.adapter, BitwardenVault)
    assert library.get_secret("swaglabs")["username"] == "standard_user"


def test_select_with_env(cli, monkeypatch):
    monkeypatch.setenv("RPA_SECRET_MANAGER", "Bitwarden")
    assert isinstance(Vault().adapter, BitwardenVault)


def test_values(cli):
    secret = BitwardenVault().get_secret("swaglabs")

    assert isinstance(secret, Secret)
    assert secret.name == "swaglabs"
    assert secret.description == ""
    assert dict(secret) == {
        "username": "standard_user",
        "password": ITEM_PASSWORD,
        "api_key": "mock-api-key",
        "enabled": "true",
        "empty": "",
    }


def test_values_without_login(cli):
    assert dict(BitwardenVault().get_secret("note")) == {"username": "from-field"}


def test_get_by_id(cli):
    assert BitwardenVault().get_secret("id-partial").name == "swaglabs-old"


def test_login_and_unlock_once(cli):
    adapter = BitwardenVault()
    adapter.get_secret("swaglabs")
    adapter.get_secret("note")

    assert cli.commands == ["status", "login", "unlock", "sync", "list", "list"]


def test_already_logged_in(cli, monkeypatch):
    monkeypatch.delenv("BW_CLIENTID")
    cli.status = "locked"
    BitwardenVault().get_secret("swaglabs")

    assert cli.commands == ["status", "unlock", "sync", "list"]


def test_existing_session(cli, monkeypatch):
    monkeypatch.setenv("BW_SESSION", SESSION)
    monkeypatch.delenv("BW_PASSWORD")
    cli.status = "locked"
    BitwardenVault().get_secret("swaglabs")

    assert cli.commands == ["status", "sync", "list"]


def test_expired_session(cli, monkeypatch):
    monkeypatch.setenv("BW_SESSION", "expired")
    cli.status = "locked"

    assert BitwardenVault().get_secret("swaglabs")["password"] == ITEM_PASSWORD


def test_not_logged_in(cli, monkeypatch):
    monkeypatch.delenv("BW_CLIENTSECRET")
    with pytest.raises(BitwardenVaultError, match="BW_CLIENTID and BW_CLIENTSECRET"):
        BitwardenVault().get_secret("swaglabs")


def test_locked_without_password(cli, monkeypatch):
    monkeypatch.delenv("BW_PASSWORD")
    cli.status = "locked"
    with pytest.raises(BitwardenVaultLockedError, match="BW_PASSWORD"):
        BitwardenVault().get_secret("swaglabs")


def test_locked_between_reads(cli):
    adapter = BitwardenVault()
    adapter.get_secret("swaglabs")

    cli.failures["list"] = "Vault is locked."
    with pytest.raises(BitwardenVaultLockedError):
        adapter.get_secret("swaglabs")

    cli.failures.clear()
    assert adapter.get_secret("swaglabs")["password"] == ITEM_PASSWORD
    assert cli.commands.count("unlock") == 2


def test_cli_not_installed(cli, monkeypatch):
    monkeypatch.setattr(vault_module.shutil, "which", lambda _: None)
    with pytest.raises(BitwardenCLINotFoundError, match="not installed"):
        BitwardenVault().get_secret("swaglabs")


@pytest.mark.parametrize("name", ["swag", "Swaglabs", "standard_user", ""])
def test_item_not_found(cli, name):
    with pytest.raises(BitwardenItemNotFoundError):
        BitwardenVault().get_secret(name)


def test_multiple_items(cli):
    with pytest.raises(BitwardenVaultError, match="id-dup-1, id-dup-2"):
        BitwardenVault().get_secret("dup")


def test_organization(cli, monkeypatch):
    monkeypatch.setenv("RPA_BITWARDEN_ORGANIZATION_ID", "org-2")
    adapter = BitwardenVault()
    adapter.get_secret("dup")
    with pytest.raises(BitwardenItemNotFoundError):
        adapter.get_secret("swaglabs")


def test_organization_and_collection(cli):
    library = Vault(
        default_adapter="Bitwarden", organization_id="org-1", collection_id="col-1"
    )
    library.get_secret("swaglabs")
    # One item is only in the organization, and the other only in the collection
    with pytest.raises(BitwardenItemNotFoundError):
        library.get_secret("dup")


def test_self_hosted_server(cli, monkeypatch):
    monkeypatch.setenv("RPA_BITWARDEN_SERVER_URL", "https://vault.example.com/")
    BitwardenVault().get_secret("swaglabs")

    assert cli.server == "https://vault.example.com"
    assert cli.commands[:3] == ["status", "config", "login"]


@pytest.mark.parametrize(
    "current, wanted",
    [
        ("https://vault.example.com", "https://vault.example.com/"),
        (None, "https://vault.bitwarden.com"),
    ],
)
def test_server_already_set(cli, current, wanted):
    cli.server = current
    BitwardenVault(server_url=wanted).get_secret("swaglabs")
    assert "config" not in cli.commands


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8080",
        "https://vault.example.com/bitwarden",
        "https://[::1]:8443",
    ],
)
def test_valid_server(cli, url):
    BitwardenVault(server_url=url).get_secret("swaglabs")
    assert cli.server == url


@pytest.mark.parametrize(
    "url",
    [
        "--help",
        "-https://vault.example.com",
        "vault.example.com",
        "ftp://vault.example.com",
        "https://",
        "https:///path",
        "https://:8080",
        "https://[::1",
        "https://vault.example.com:port",
        "https://vault.example.com/a b",
        " https://vault.example.com",
        "https://vault.example.com\n",
        "https://vault.example.com&calc",
        "https://vault.example.com|calc",
        "https://vault.example.com>file",
        "https://vault.example.com^",
        "https://vault.example.com/%PATH%",
        'https://vault.example.com"',
        "https://vault.example.com/$(id)",
        "https://vault.example.com;id",
        f"https://user:{PASSWORD}@vault.example.com",
    ],
)
@pytest.mark.parametrize("from_env", [True, False])
def test_invalid_server(cli, monkeypatch, url, from_env):
    if from_env:
        monkeypatch.setenv("RPA_BITWARDEN_SERVER_URL", url)
    adapter = BitwardenVault(server_url=None if from_env else url)
    with pytest.raises(BitwardenVaultError, match="Invalid Bitwarden server") as err:
        adapter.get_secret("swaglabs")

    assert_no_secrets(str(err.value))
    assert err.value.__context__ is None
    assert not cli.calls


def test_logged_in_to_another_server(cli):
    cli.status = "locked"
    with pytest.raises(BitwardenVaultError, match="bw logout"):
        BitwardenVault(server_url="https://vault.example.com").get_secret("swaglabs")
    assert cli.commands == ["status"]


def test_set_secret(cli):
    with pytest.raises(NotImplementedError):
        BitwardenVault().set_secret(Secret("swaglabs", "", {}))
    assert not cli.calls


def test_secrets_only_in_needed_environments(cli, monkeypatch):
    for name in ("BW_CLEANEXIT", "BW_QUIET", "BW_RESPONSE"):
        monkeypatch.setenv(name, "true")
    BitwardenVault().get_secret("swaglabs")

    for args, env in cli.calls:
        assert_no_secrets(" ".join(args))
        assert ("BW_PASSWORD" in env) == (args[0] == "unlock")
        assert ("BW_CLIENTSECRET" in env) == (args[0] == "login")
        assert env["BW_NOINTERACTION"] == "true"
        assert not {"BW_CLEANEXIT", "BW_QUIET", "BW_RESPONSE"} & set(env)
    assert vault_module.os.getenv("BW_SESSION") is None


def test_secrets_not_logged(cli, caplog):
    caplog.set_level(logging.DEBUG)
    secret = Vault(default_adapter="Bitwarden").get_secret("swaglabs")

    assert_no_secrets(caplog.text)
    assert_no_secrets(repr(secret))


@pytest.mark.parametrize("command", ["login", "unlock", "sync", "list"])
def test_error_details_without_secrets(cli, command):
    cli.failures[command] = f"at mock.js:1\nSome reason {CLIENT_SECRET} {PASSWORD}\n"
    with pytest.raises(BitwardenVaultError) as err:
        BitwardenVault().get_secret("swaglabs")

    assert str(err.value) == (
        f"Bitwarden CLI command `bw {command}` failed: Some reason *** ***"
    )


def test_error_without_details(cli):
    cli.failures["sync"] = ""
    with pytest.raises(BitwardenVaultError, match="`bw sync` failed: exit code 1"):
        BitwardenVault().get_secret("swaglabs")


def test_invalid_output(cli, monkeypatch):
    monkeypatch.setattr(cli, "do_list", lambda *_: f'[{{"password": "{ITEM_PASSWORD}"')
    with pytest.raises(BitwardenVaultError, match="Unexpected output") as err:
        BitwardenVault().get_secret("swaglabs")

    # The JSON error would include the output
    assert err.value.__context__ is None


def test_timeout(cli):
    cli.failures["list"] = subprocess.TimeoutExpired("bw", 120, output=ITEM_PASSWORD)
    with pytest.raises(BitwardenVaultError, match="took over 120 seconds") as err:
        BitwardenVault().get_secret("swaglabs")

    assert err.value.__context__ is None
