"""PendingCommand.shown_by: when a report shows a command done."""

from unittest import TestCase

from custom_components.kumo_cloud.pending import PendingCommand


def shown(commands: dict, report: dict) -> bool:
    return PendingCommand(commands).shown_by(report, set(commands))


class ShownByTests(TestCase):
    def test_off_is_shown_by_power_zero_or_mode_off(self):
        # The cloud reports off as power 0 and may leave the mode as it was.
        for report, expected in (
            ({"operationMode": "cool", "power": 0}, True),
            ({"operationMode": "off", "power": 1}, True),
            ({"operationMode": "off", "power": 0}, True),
            ({"operationMode": "cool", "power": 1}, False),
            ({"operationMode": "cool"}, False),
        ):
            with self.subTest(report=report):
                self.assertIs(shown({"operationMode": "off"}, report), expected)

    def test_a_mode_is_not_shown_while_the_unit_is_off(self):
        """power 0 with the commanded mode is the unit still off."""
        for mode, reported in (
            ("cool", "cool"),
            ("heat", "heat"),
            ("auto", "auto"),
            ("auto", "autoCool"),
            ("auto", "autoHeat"),
        ):
            with self.subTest(mode=mode, reported=reported):
                command = {"operationMode": mode}
                on = {"operationMode": reported, "power": 1}
                self.assertIs(shown(command, on), True)
                self.assertIs(shown(command, {**on, "power": 0}), False)

    def test_auto_is_shown_by_its_stages_only(self):
        self.assertIs(
            shown({"operationMode": "auto"}, {"operationMode": "cool", "power": 1}),
            False,
        )
        self.assertIs(
            shown({"operationMode": "cool"}, {"operationMode": "autoCool", "power": 1}),
            False,
        )

    def test_setpoint_is_shown_within_a_quarter_degree(self):
        """Setpoints are stored at 0.5 C steps: 0.25 off is the same step."""
        for reported, expected in (
            (22.0, True),
            (22.25, True),
            (21.75, True),
            (22.255, True),
            (22.265, False),
            (22.5, False),
            (21.5, False),
            (22.3, False),
        ):
            with self.subTest(reported=reported):
                self.assertIs(shown({"spCool": 22.0}, {"spCool": reported}), expected)

    def test_setpoint_int_and_float_compare_as_numbers(self):
        self.assertIs(shown({"spHeat": 20}, {"spHeat": 20.0}), True)
        self.assertIs(shown({"spHeat": 20}, {"spHeat": 20.255}), True)
        self.assertIs(shown({"spHeat": 20.255}, {"spHeat": 20}), True)
        self.assertIs(shown({"spHeat": 20}, {"spHeat": 20.265}), False)
        self.assertIs(shown({"spHeat": 20.265}, {"spHeat": 20}), False)
        self.assertIs(shown({"spHeat": 20.0}, {"spHeat": None}), False)

    def test_other_values_must_match_exactly(self):
        self.assertIs(shown({"fanSpeed": "quiet"}, {"fanSpeed": "quiet"}), True)
        self.assertIs(shown({"fanSpeed": "quiet"}, {"fanSpeed": "auto"}), False)
        self.assertIs(shown({"fanSpeed": "quiet"}, {}), False)

    def test_only_the_given_keys_count(self):
        command = PendingCommand({"spCool": 22.0, "fanSpeed": "quiet"})
        report = {"spCool": 22.0, "fanSpeed": "auto"}
        self.assertIs(command.shown_by(report, {"spCool"}), True)
        self.assertIs(command.shown_by(report, {"spCool", "fanSpeed"}), False)
