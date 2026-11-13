import jwt

from .core import Problem


class Clerk:
    def __init__(self, settings):
        self.issuer = settings.issuer
        self.origins = settings.origins
        self.audience = settings.audience
        self.keys = jwt.PyJWKClient(self.issuer + "/.well-known/jwks.json", timeout=5)

    def subject(self, token):
        if not token or len(token) > 8192:
            raise Problem("Unauthenticated", 401)
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
                raise jwt.InvalidTokenError()
            key = self.keys.get_signing_key(header["kid"]).key
            claims = jwt.decode(token, key, algorithms=["RS256"], issuer=self.issuer,
                                audience=self.audience,
                                options={"require": ["exp", "nbf", "iat", "sub", "sid", "azp"],
                                         "verify_aud": self.audience is not None})
        except (jwt.PyJWTError, ValueError, TypeError):
            raise Problem("Unauthenticated", 401) from None
        if (claims["azp"] not in self.origins or claims.get("sts") == "pending"
                or not isinstance(claims["sid"], str) or not claims["sid"].startswith("sess_")
                or not claims["sub"].startswith("user_") or len(claims["sub"]) > 255):
            raise Problem("Unauthenticated", 401)
        return claims["sub"]
