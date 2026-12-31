import json
import requests
import os
from retry import retry
import logging

API_URL = {
    "prod": "https://api.sumit-labs.com",
    "tenants": "https://api.{tenant}.sumit-labs.com",
    "aws": "https://api.il-aws.sumit-ai.com",
}

class APIEPS:
    login = 'login'
    realtime_update = 'realtime/set_status'

class APIHelper:
    # login: (connect, read) seconds - without it a stalled network blocks the caller forever
    _LOGIN_TIMEOUT = (10, 30)

    def __init__(self, cred_path, env="prod", onprem=False, verify_ssl=None) -> None:
        """
        Initializes the APIHelper.

        Args:
        - cred_path (str|dict): The credential json path or dict object of the credentials
        - env (str): api environment. 'prod' for cloud env. default is 'prod'
        - verify_ssl (bool | None): if False - ignore ssl verification and self-sigend urls.
        """        
        self._env = env
        self.verify_ssl = verify_ssl
        if env not in API_URL:
            if onprem and env.startswith('http'):
                self.api_url = env
            else:
                self.api_url = API_URL["tenants"].format(tenant=env)
        else:
            self.api_url = API_URL[env]
        self.token = None
        self.invalid_token_code = 401
        if isinstance(cred_path, dict):
            self.login_sa = cred_path.copy()
        elif isinstance(cred_path, str):
            if not os.path.exists(cred_path):
                raise Exception(f"credential file doesn't exists: {cred_path}")
            try:
                logging.info("Sumit SDK load credentials")
                self.login_sa = self.load_cred(cred_path)
            except Exception as e:
                logging.error(f"failed to load credentials: {e}")
                return
        else:
            raise Exception(f"cred_path should be json object (dict) or file path (str)")
        self.login()

    @retry(tries=3, delay=10)
    def load_cred(self, path):
        with open(path, 'r') as fd:
            return json.load(fd)
    
    @retry(tries=3, delay=10)
    def try_login(self):
        t = requests.post(f"{self.api_url}/{APIEPS.login}", json=self.login_sa, verify=self.verify_ssl,
                          timeout=self._LOGIN_TIMEOUT)
        self.token = t.json()['token']
    
    def login(self):
        """
        Logs in using the provided credentials, and sets the token.

        """        
        try:
            self.try_login()
        except Exception as e:
            logging.error(f"Sumit: failed to login: {e}")
    
    def safe_call(self, endpoint: str, data: dict, re_login=True, raise_on_failure=False, timeout=None):
        """
        Makes a safe POST request to the given API endpoint. if not logged in, or token is expired - automatically reconnect

        Args:
        - endpoint (str): The API endpoint to make the request to.
        - data (dict): The JSON data to send in the request.
        - raise_on_failure (bool): raise the request's error (e.g. no network) instead of returning None.
        - timeout (float | tuple | None): requests' timeout - (connect, read) seconds. None waits forever.

        Returns:
        - requests.Response, or None when the request failed (and raise_on_failure is False).
        """            
        if not self.token:
            self.login()
        try:
            ret = requests.post(f"{self.api_url}/{endpoint}", json=data, headers={"Authorization": f"Bearer {self.token}"}, verify=self.verify_ssl, timeout=timeout)
            if ret.status_code == self.invalid_token_code:
                self.token = None
                self.login()
                if re_login:
                    return self.safe_call(endpoint, data, re_login=False, raise_on_failure=raise_on_failure, timeout=timeout)
            return ret
        except Exception as e:
            if raise_on_failure:
                raise
            logging.warning(f"Sumit: {endpoint} request failed: {e}")

    def safe_call_args(self, endpoint: str, re_login=True, **kwargs):
        """
        same as safe_call, with flexible arguments for request
        """            
        if not self.token:
            self.login()
        try:
            ret = requests.post(f"{self.api_url}/{endpoint}", headers={"Authorization": f"Bearer {self.token}"}, verify=self.verify_ssl, **kwargs)
            if ret.status_code == self.invalid_token_code:
                self.token = None
                self.login()
                if re_login:
                    return self.safe_call(endpoint, re_login=False, **kwargs)
            return ret
        except:
            pass
