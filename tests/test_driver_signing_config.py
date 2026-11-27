from pathlib import Path
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
NS = {'m': 'http://schemas.microsoft.com/developer/msbuild/2003'}


class DriverSigningConfigurationTests(unittest.TestCase):
    def test_sign_mode_off_is_a_project_property_not_driver_sign_metadata(self):
        project = ET.parse(ROOT / 'driver/runtime/AimsOrbitGameRuntime.vcxproj').getroot()
        sign_mode = project.find("m:PropertyGroup/m:SignMode", NS)
        self.assertIsNotNone(sign_mode)
        self.assertEqual(sign_mode.text, 'Off')
        self.assertIsNone(project.find('.//m:DriverSign/m:SignMode', NS))

    def test_sha256_file_digest_is_configured(self):
        project = ET.parse(ROOT / 'driver/runtime/AimsOrbitGameRuntime.vcxproj').getroot()
        digest = project.find('.//m:DriverSign/m:FileDigestAlgorithm', NS)
        self.assertIsNotNone(digest)
        self.assertEqual(digest.text.lower(), 'sha256')

    def test_github_workflow_disables_implicit_signing_and_signs_explicitly(self):
        workflow = (ROOT / '.github/workflows/build-driver.yml').read_text(encoding='utf-8')
        self.assertIn('/p:SignMode=Off', workflow)
        self.assertIn('sign /v /fd SHA256', workflow)
        self.assertIn('verify /pa /v', workflow)
        self.assertIn('AimsOrbitGameRuntime-TestSigning.cer', workflow)
        self.assertIn('AIMS-ORBIT-GameRuntime-x64-Release', workflow)

    def test_workflow_checks_exact_protocol_header_before_build(self):
        workflow = (ROOT / '.github/workflows/build-driver.yml').read_text(encoding='utf-8')
        self.assertIn('Verify repository root and required runtime header', workflow)
        self.assertIn('Wrong/old protocol header', workflow)
        self.assertIn('Protocol header SHA-256', workflow)
        self.assertIn('Write-Host "Commit: $env:GITHUB_SHA"', workflow)
        self.assertIn("driver\\runtime\\include\\AimsOrbitRuntimeProtocol.h", workflow)

    def test_workflow_uses_node24_compatible_actions(self):
        workflow = (ROOT / '.github/workflows/build-driver.yml').read_text(encoding='utf-8')
        for action in ('actions/checkout@v7', 'actions/setup-python@v7',
                       'microsoft/setup-msbuild@v3', 'actions/upload-artifact@v7'):
            self.assertIn(action, workflow)

    def test_local_build_script_disables_implicit_signing(self):
        script = (ROOT / 'build_game_runtime.ps1').read_text(encoding='utf-8')
        self.assertIn('"/p:SignMode=Off"', script)


if __name__ == '__main__':
    unittest.main()
