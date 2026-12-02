import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from regen.infrastructure.provider_runtime import (clean_runtime_arguments, prepare_provider_home,
    provider_isolation_options, provider_requires_auth, provider_runtime)


class ProviderRuntimeTests(unittest.TestCase):
    def fixture(self, root):
        env = root/'deepseek.env';env.write_text('DEEPSEEK_API_KEY=test-only\n');env.chmod(0o600)
        catalog = root/'models.json';catalog.write_text(json.dumps({'models':[]}))
        return {'provider_runtime':{
            'name':'deepseek','base_url':'https://api.deepseek.com/','wire_api':'responses',
            'env_key':'DEEPSEEK_API_KEY','env_file':str(env),
            'allowed_hosts':['api.deepseek.com'],'model_catalog':str(catalog),
            'model_catalog_sha256':hashlib.sha256(catalog.read_bytes()).hexdigest(),
            'auto_compact_token_limit':995891}}

    def test_prepares_disposable_home_without_copying_secret(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);settings=self.fixture(root);home=root/'home';home.mkdir()
            runtime=prepare_provider_home(home,settings,reasoning_effort='low')
            self.assertEqual(runtime['name'],'deepseek')
            text=(home/'config.toml').read_text()
            self.assertIn('model_provider = "deepseek"',text)
            self.assertIn('model_auto_compact_token_limit = 995891',text)
            self.assertNotIn('test-only',text)
            self.assertEqual(json.loads((home/'provider-models.json').read_text()),{'models':[]})
            self.assertFalse(provider_requires_auth(settings))
            self.assertNotIn('--ignore-user-config',clean_runtime_arguments(settings,'low'))
            self.assertEqual(provider_isolation_options(settings),{
                'provider_hosts':['api.deepseek.com'],'environment_file':str(root/'deepseek.env')})

    def test_rejects_widened_origin_bad_secret_mode_and_changed_catalog(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);settings=self.fixture(root)
            settings['provider_runtime']['allowed_hosts'].append('api.openai.com')
            with self.assertRaisesRegex(ValueError,'egress hosts'):provider_runtime(settings)
            settings=self.fixture(root);Path(settings['provider_runtime']['env_file']).chmod(0o644)
            with self.assertRaisesRegex(ValueError,'mode 0600'):provider_runtime(settings)
            Path(settings['provider_runtime']['env_file']).chmod(0o600)
            Path(settings['provider_runtime']['model_catalog']).write_text('{}')
            with self.assertRaisesRegex(ValueError,'catalog hash'):provider_runtime(settings)

    def test_default_provider_keeps_auth_requirement(self):
        self.assertIsNone(provider_runtime({}))
        self.assertTrue(provider_requires_auth({}))
        self.assertIn('--ignore-user-config',clean_runtime_arguments({},'medium'))


if __name__=='__main__':unittest.main()
