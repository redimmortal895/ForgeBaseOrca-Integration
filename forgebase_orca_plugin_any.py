# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "ForgeBase Integration"
# description = "Verbindet OrcaSlicer mit ForgeBase (Rohling / Starter-Plugin)."
# author = "redimmortal895"
# version = "0.1.0"
# ///

import orca


class ForgeBaseHelloScript(orca.script.ScriptPluginCapabilityBase):
    def get_name(self):
        return "ForgeBase Test"

    def execute(self):
        return orca.ExecutionResult.success("ForgeBase Plugin-Rohling erfolgreich geladen!")


@orca.plugin
class ForgeBasePlugin(orca.base):
    def register_capabilities(self):
        orca.register_capability(ForgeBaseHelloScript)
