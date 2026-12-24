import json
import logging
import re
from ._az_cli import az_cli, az_cli_with_error_output
from ._utils import wait_until
from datetime import timedelta
from ._exceptions import AzCommandError, InvalidState, OperationTimedoutError


def _find_named_resource(name, *list_command):
    output, err = az_cli(*list_command, '--output', 'json')
    if err:
        raise AzCommandError(f'Could not look up Azure resource {name}.')
    resources = json.loads(output)
    if not isinstance(resources, list):
        raise AzCommandError(f'Expected an Azure resource list while looking up {name}.')
    return next((resource for resource in resources
                 if resource['name'].casefold() == name.casefold()), None)


def _find_arm_resource(config, resource_type, name):
    resource = _find_named_resource(
        name, 'resource', 'list', '--resource-group', f'"{config["resourceGroup"]}"',
        '--resource-type', resource_type, '--name', f'"{name}"')
    if resource is None:
        return None

    output, stderr, err = az_cli_with_error_output(
        'resource', 'show', '--ids', f'"{resource["id"]}"', '--output', 'json')
    if err:
        if re.search(r'^(?:ERROR:\s*\(ResourceNotFound\)|Code:[ \t]*ResourceNotFound[ \t]*\r?$)',
                     stderr, re.MULTILINE):
            return None
        raise AzCommandError(f'Could not read Azure resource {resource["id"]}: {stderr.strip() or f"exit code {err}"}')
    if stderr:
        logging.debug('%s', stderr.strip())
    return json.loads(output)


def _require_succeeded(resource_id, state):
    if state != 'Succeeded':
        raise InvalidState(
            f'{resource_id} is in provisioning state {state}. Wait for it to finish or resolve '
            'the Azure provisioning failure before rerunning onboarding.')


def _wait_until_appliance_is_in_running_state(config: dict, timeout: timedelta):
    logging.info(f'Waiting until Appliance is in RUNNING state.')
    resource_group = config['resourceGroup']
    appliance_name = config['nameForApplianceInAzure']
    def wrapper():
        res, err = az_cli('arcappliance', 'show',
            '--resource-group', f'"{resource_group}"',
            '--name', f'"{appliance_name}"'
        )
        if not err:
            res = json.loads(res)
            state = res['properties']['status']
            logging.info(f'Appliance is in {state} state.')
            return state
        logging.error('Get appliance operation failed.')
    try:
        wait_until(wrapper, 'Running', timeout, frequency=timedelta(seconds=30))
        logging.info(f'Appliance is in RUNNING state.')
    except TimeoutError:
        raise OperationTimedoutError(f'Timeout occured while waiting for Appliance to be in RUNNING state.')