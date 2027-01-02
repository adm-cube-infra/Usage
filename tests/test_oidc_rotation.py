"""An already-running worker must accept an issuer rollover, then forget retired keys."""
import os
import time
import unittest
from unittest.mock import patch

from authlib.integrations.flask_client import FlaskOAuth2App, OAuth
from flask import Flask
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import ECKey, RSAKey

from adm_accounting import cube


class Rotation(unittest.TestCase):
    def test_stale_discovery(self):
        issuer = "https://id.example.org/application/o/test/"
        app = Flask(__name__)
        with patch.object(cube, "ISSUER", issuer), patch.object(cube, "TOKEN_ISSUER", issuer), \
                patch.dict(os.environ, CUBE_CLIENT="test"), \
                patch("pathlib.Path.read_text", return_value="test"), \
                patch("pathlib.Path.read_bytes", return_value=b"test"), \
                patch.object(OAuth, "register") as register:
            cube.setup(app, None)
            cls = register.call_args.kwargs["client_cls"]
            client = cls(None, "test", client_id="test")
            client.server_metadata.update(issuer=issuer, jwks_uri=issuer + "jwks/",
                                          id_token_signing_alg_values_supported=["RS256"])
            now = int(time.time())
            payload = dict(iss=issuer, sub="test", aud="test", iat=now, exp=now+200, nonce="abc")
            keys, tokens = [], []
            for alg, key in (("RS256", RSAKey.generate_key(2048)), ("ES384", ECKey.generate_key("P-384")), ("ES256", ECKey.generate_key("P-256"))):
                keys.append(dict(key.as_dict(private=False), alg=alg, use="sig", kid=alg))
                tokens.append(dict(id_token=jwt.encode({"alg": alg, "kid": alg}, payload, key, algorithms=[alg])))
            with patch.object(FlaskOAuth2App, "fetch_jwk_set", return_value=dict(keys=keys)) as fetch:
                for token in tokens:
                    self.assertEqual(client.parse_id_token(token, "abc")["sub"], "test")
                keys.pop(0)
                self.assertEqual(client.parse_id_token(tokens[1], "abc")["sub"], "test")
                with self.assertRaises((ValueError, JoseError)):
                    client.parse_id_token(tokens[0], "abc")
                self.assertTrue(all(c.kwargs.get("force") for c in fetch.call_args_list))
