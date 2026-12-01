"""Service contract and invocation-local capability negotiation (no credentials)."""
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from functools import cached_property

from . import __version__

API = 5
# The sole advertised-feature registry: capability -> service predicate.
FEATURES = {
    'run.known_hosts': lambda service: True,
    'run.limit_checked': lambda service: True,
    'run.skip_tags': lambda service: True,
    'run.tags': lambda service: True,
    'serve.run_only': lambda service: service.settings.mode == 'run-only',
}
# A command/flag declares its requirement here: (command, attribute) -> (feature, remedy).
REQUIREMENTS = {
    ('run', 'limit'): ('run.limit_checked', 'upgrade the service or drop --limit'),
    ('run', 'skip_tags'): ('run.skip_tags', 'upgrade the service or drop --skip-tags'),
    ('run', 'tags'): ('run.tags', 'upgrade the service or drop --tags'),
    ('run', None): ('run.known_hosts', 'upgrade the service to provide trusted host-key configuration'),
}


class ContractError(RuntimeError):
    pass


def advertised(service):
    return dict(api=API, version=__version__,
                features=sorted(name for name, enabled in FEATURES.items() if enabled(service)))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@dataclass
class ServiceContract:
    url: str

    @cached_property
    def info(self):
        try:
            request = urllib.request.Request(self.url.rstrip('/') + '/api/version')
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=10) as response:
                data = json.loads(response.read(65536))
            if (not isinstance(data, dict) or type(data.get('api')) is not int or data['api'] < 1
                    or not isinstance(data.get('version'), str)
                    or not re.fullmatch(r'[0-9][0-9A-Za-z.+!-]{0,63}', data['version'])
                    or not isinstance(data.get('features'), list)
                    or any(not isinstance(x, str) or not re.fullmatch(r'[a-z][a-z0-9_.]*', x)
                           for x in data['features'])):
                raise ValueError()
            return data
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return dict(api=1, version='unknown', features=[])
            raise ContractError('service version unreachable') from None
        except Exception:
            raise ContractError('service version unreachable') from None

    def require(self, feature, remedy):
        info = self.info
        if feature not in info['features']:
            raise ContractError(f"service ferry {info['version']} (API {info['api']}) lacks {feature}; {remedy}")


def check_requirements(command, args):
    """One cache object per invocation; negotiate even when no optional feature is needed."""
    contract = ServiceContract(args.service)
    contract.info
    for (cmd, attribute), (feature, remedy) in REQUIREMENTS.items():
        if cmd == command and (attribute is None or getattr(args, attribute, None) is not None):
            contract.require(feature, remedy)
    return contract
