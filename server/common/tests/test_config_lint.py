from __future__ import annotations

import copy
import unittest

from common.config import CONFIG_DEFAULTS
from common.config_lint import ERROR, WARNING, lint_configuration, listeners, race_relay_channels


def _values(**changes: dict[str, str]) -> dict[str, dict[str, str]]:
    values = {scope: dict(defaults) for scope, defaults in copy.deepcopy(CONFIG_DEFAULTS).items()}
    values["global"]["PUBLIC_HOST"] = "192.168.1.10"
    # Mirror the shipped config/server.toml rather than the code defaults.
    values["u2"]["GAME_MAX_PLAYERS"] = "6"
    values["carbon"]["DLC_STORE_ENABLED"] = "true"
    for scope, update in changes.items():
        values[scope].update(update)
    return values


class ConfigLintTests(unittest.TestCase):
    def levels(self, findings, key):
        return [item.level for item in findings if item.key == key]

    def test_default_configuration_has_no_errors(self) -> None:
        findings = lint_configuration(_values())
        self.assertEqual([item for item in findings if item.level == ERROR], [])

    def test_port_collision_is_reported_with_both_keys(self) -> None:
        findings = lint_configuration(_values(carbon={"MAD_LISTEN": "0.0.0.0:18210"}))
        errors = [item for item in findings if item.level == ERROR]
        self.assertEqual(len(errors), 1)
        self.assertIn("18210", errors[0].message)
        self.assertIn("carbon.", errors[0].message)

    def test_collision_in_disabled_game_is_ignored(self) -> None:
        values = _values(carbon={"MAD_LISTEN": "0.0.0.0:20921"})
        self.assertTrue(any(i.level == ERROR for i in lint_configuration(values)))
        self.assertFalse(any(i.level == ERROR for i in lint_configuration(values, games=("u2", "mw"))))
        self.assertFalse(any(i.level == ERROR for i in lint_configuration(values, games=("carbon",))))

    def test_udp_and_tcp_on_same_port_do_not_collide(self) -> None:
        values = _values(carbon={"RACE_LISTEN": "0.0.0.0:18210"})
        self.assertFalse(any(i.level == ERROR for i in lint_configuration(values)))

    def test_relay_range_overlaps(self) -> None:
        values = _values(carbon={"RACE_LISTEN": "0.0.0.0:20003"})
        self.assertTrue(any(i.level == ERROR for i in lint_configuration(values)))
        self.assertEqual(race_relay_channels(values, ("mw",)), 4)
        self.assertEqual(race_relay_channels(values, ("u2", "mw")), 6)

    def test_loopback_public_host_warns(self) -> None:
        findings = lint_configuration(_values(**{"global": {"PUBLIC_HOST": "127.0.0.1"}}))
        self.assertEqual(self.levels(findings, "server.PUBLIC_HOST"), [WARNING])

    def test_exposed_dlc_page_and_open_auth_warn(self) -> None:
        findings = lint_configuration(_values(
            carbon={"DLC_STORE_LISTEN": "0.0.0.0:18081"}, **{"global": {"AUTH_MODE": "open"}}))
        self.assertIn(WARNING, self.levels(findings, "carbon.DLC_STORE_LISTEN"))
        self.assertIn(WARNING, self.levels(findings, "server.AUTH_MODE"))

    def test_invalid_value_is_reported_not_raised(self) -> None:
        findings = lint_configuration(_values(u2={"GAME_MAX_PLAYERS": "abc"}))
        self.assertTrue(any(i.level == ERROR for i in findings))

    def test_public_port_mismatch_warns(self) -> None:
        findings = lint_configuration(_values(carbon={"FESL_PUBLIC_PORT": "28210"}))
        self.assertEqual(self.levels(findings, "carbon.FESL_PUBLIC_PORT"), [WARNING])

    def test_listeners_follow_selected_games(self) -> None:
        keys = {item.key for item in listeners(_values(), ("carbon",))}
        self.assertIn("carbon.FESL_LISTEN", keys)
        self.assertNotIn("underground2.LOBBY_LISTEN", keys)
        self.assertNotIn("server.RACE_RELAY_LISTEN", keys)


if __name__ == "__main__":
    unittest.main()
