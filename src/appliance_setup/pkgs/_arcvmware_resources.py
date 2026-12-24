import json
import logging
import re
from datetime import timedelta
from typing import List, Tuple

from pkgs._utils import safe_escape_characters
from ._az_cli import az_cli
from ._exceptions import AzCommandError, InvalidState
from ._azure_resource_validations import (
    _find_arm_resource, _require_succeeded,
    _wait_until_appliance_is_in_running_state,
)

class ArcVMwareResources(object):

    _config: dict
    _custom_location_type = 'Microsoft.ExtendedLocation/customLocations'
    _vcenter_type = 'Microsoft.ConnectedVMwarevSphere/vcenters'

    def __init__(self, config: dict) -> None:
        self._config = config

    def create(self, appliance_id, extension_id):
        cl = self._create_cl(appliance_id, extension_id)
        if cl is not None:
            return self._connect_vcenter(cl)

    def delete(self):
        config = self._config
        for resource_type, name, delete_resource in (
                (self._vcenter_type, config['nameForVCenterInAzure'], self._delete_vcenter),
                (self._custom_location_type, config['customLocationAzureName'], self._delete_cl)):
            resource = _find_arm_resource(config, resource_type, name)
            if resource is not None:
                delete_resource()
                if _find_arm_resource(config, resource_type, name) is not None:
                    raise InvalidState(f'{resource["id"]} still exists after offboarding.')

    def check_resource_health(self) -> Tuple[List[str], List[str], bool]:
        config = self._config
        prefix = f'/subscriptions/{config["subscriptionId"]}/resourceGroups/{config["resourceGroup"]}/providers'
        bridge_id = f'{prefix}/Microsoft.ResourceConnector/appliances/{config["nameForApplianceInAzure"]}'
        location_id = f'{prefix}/{self._custom_location_type}/{config["customLocationAzureName"]}'
        unhealthy = []
        missing = []
        has_existing_resources = False
        for resource_type, name in (
                (self._custom_location_type, config['customLocationAzureName']),
                (self._vcenter_type, config['nameForVCenterInAzure'])):
            resource = _find_arm_resource(config, resource_type, name)
            if resource is None:
                missing.append(f'{resource_type} {name}')
                continue
            has_existing_resources = True
            properties = resource['properties']
            if resource_type == self._custom_location_type:
                expected = ((properties.get('hostResourceId'), bridge_id),)
            else:
                expected = (
                    ((resource.get('extendedLocation') or {}).get('name'), location_id),
                    (properties.get('fqdn'), config['vCenterFQDN']),
                    (properties.get('port'), config['vCenterPort']),
                )
            if any(actual is not None and str(actual).casefold() != str(target).casefold()
                   for actual, target in expected):
                raise InvalidState(f'{resource["id"]} does not match the onboarding configuration.')
            if properties['provisioningState'] != 'Succeeded':
                unhealthy.append(f'{resource["id"]} (provisioningState: {properties["provisioningState"]})')
        return unhealthy, missing, has_existing_resources

    def _create_cl(self, appliance_id, extension_id) -> str:
        config = self._config
        name = config['customLocationAzureName']
        custom_location = _find_arm_resource(config, self._custom_location_type, name)
        if custom_location is not None:
            properties = custom_location['properties']
            _require_succeeded(custom_location['id'], properties['provisioningState'])
            extension_ids = {value.casefold() for value in properties['clusterExtensionIds']}
            if (properties['hostResourceId'].casefold() != appliance_id.casefold()
                    or extension_id.casefold() not in extension_ids):
                raise InvalidState(f'{custom_location["id"]} does not match the configured resource bridge or extension.')
            logging.info('Reusing custom location %s.', custom_location['id'])
            return custom_location['id']

        logging.info('Creating Custom Location...')

        _wait_until_appliance_is_in_running_state(config, timeout=timedelta(minutes=10))

        location = config['location']
        rg = config['resourceGroup']
        k8s_namespace = re.sub('[^a-zA-Z0-9-]', '-', name.lower())
        res, err = az_cli('customlocation', 'create',
            '--resource-group', f'"{rg}"',
            '--name', f'"{name}"',
            '--cluster-extension-ids', f'"{extension_id}"',
            '--host-resource-id', f'"{appliance_id}"',
            '--namespace', f'"{k8s_namespace}"',
            '--location', f'"{location}"'
        )
        if err:
            raise AzCommandError('Create Custom Location failed.')
        logging.info("Create Custom Location succeeded")

        # Adding explicit get call to work around ongoing issue where
        # Az CLI put calls do not return the complete resource payload
        res, err = az_cli('customlocation', 'show',
                          '--resource-group', f'"{rg}"',
                          '--name', f'"{name}"'
                          )
        res = json.loads(res)
        return res['id']

    def _delete_cl(self):
        config = self._config
        logging.info('Deleting Custom Location...')
        rg = config['resourceGroup']
        name = config['customLocationAzureName']
        _, err = az_cli('customlocation', 'delete', '-y',
            '--resource-group', f'"{rg}"',
            '--name', f'"{name}"'
        )
        if err:
            raise AzCommandError('Delete Custom Location failed.')

        logging.info("Delete Custom Location succeeded")

    def _connect_vcenter(self, custom_location_id: str):
        config = self._config
        location = config['location']
        rg = config['resourceGroup']
        name = config['nameForVCenterInAzure']
        fqdn = config['vCenterFQDN']
        port = config['vCenterPort']
        vcenter = _find_arm_resource(config, self._vcenter_type, name)
        if vcenter is not None:
            properties = vcenter['properties']
            _require_succeeded(vcenter['id'], properties['provisioningState'])
            if (vcenter['extendedLocation']['name'].casefold() != custom_location_id.casefold()
                    or properties['fqdn'].casefold() != fqdn.casefold()
                    or str(properties['port']) != str(port)):
                raise InvalidState(f'{vcenter["id"]} does not match the configured custom location or vCenter endpoint.')
            logging.info('Reusing connected vCenter %s.', vcenter['id'])
            return vcenter['id']

        logging.info('Connecting vCenter...')
        _wait_until_appliance_is_in_running_state(config, timeout=timedelta(minutes=10))

        username = config['vCenterUserName']
        password = config['vCenterPassword']
        res, err = az_cli('connectedvmware', 'vcenter', 'connect',
            '--resource-group', f'"{rg}"',
            '--name', f'"{name}"',
            '--location', f'"{location}"',
            '--custom-location', f'"{custom_location_id}"',
            '--fqdn', f'"{fqdn}"',
            '--port', f'"{port}"',
            '--username', f'"{username}"',
            '--password="{}"'.format(safe_escape_characters(password))
        )
        if err:
            raise AzCommandError('Connect vCenter failed.')
        logging.info("Connect vCenter succeeded")

        # Adding explicit get call to work around ongoing issue where
        # Az CLI put calls do not return the complete resource payload
        res, err = az_cli('connectedvmware', 'vcenter', 'show',
                          '--resource-group', f'"{rg}"',
                          '--name', f'"{name}"'
                          )
        res = json.loads(res)
        return res['id']

    def _delete_vcenter(self):
        config = self._config
        logging.info('Deleting vCenter...')
        rg = config['resourceGroup']
        name = config['nameForVCenterInAzure']
        _, err = az_cli('connectedvmware', 'vcenter', 'delete', '--yes',
            '--resource-group', f'"{rg}"',
            '--name', f'"{name}"',
        )
        if err:
            raise AzCommandError('Delete vCenter failed.')

        logging.info("Delete vCenter succeeded")
        
