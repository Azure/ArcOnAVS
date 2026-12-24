import json
import tempfile
import unittest
from contextlib import ExitStack
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from pkgs import ApplianceSetup, ArcVMwareResources
from pkgs._exceptions import AzCommandError, InvalidInputError, InvalidState
from run import _is_registered_with_private_cloud, _onboard


class OnboardingResumeTests(unittest.TestCase):
    config = {
        'subscriptionId': 'subscription',
        'resourceGroup': 'group',
        'privateCloud': 'Example-Cloud',
        'location': 'West US',
        'nameForApplianceInAzure': 'bridge',
        'customLocationAzureName': 'custom-location',
        'nameForVCenterInAzure': 'vcenter',
        'vCenterFQDN': 'vcenter.example.test',
        'vCenterPort': '443',
        'vCenterUserName': 'user',
        'vCenterPassword': 'password',
        'applianceControlPlaneIpAddress': '192.0.2.2',
        'isAVS': True,
    }

    def setUp(self):
        prefix = '/subscriptions/subscription/resourceGroups/group/providers'
        self.bridge_id = prefix + '/Microsoft.ResourceConnector/appliances/bridge'
        self.extension_id = self.bridge_id + '/providers/Microsoft.KubernetesConfiguration/extensions/azure-vmwareoperator'
        self.location_id = prefix + '/Microsoft.ExtendedLocation/customLocations/custom-location'
        self.vcenter_id = prefix + '/Microsoft.ConnectedVMwarevSphere/vcenters/vcenter'
        self.resources = {
            'bridge': {
                'id': self.bridge_id, 'location': 'westus',
                'properties': {'provisioningState': 'Succeeded', 'status': 'Running',
                               'infrastructureConfig': {'provider': 'VMWare'}},
            },
            'custom-location': {
                'id': self.location_id, 'location': 'westus',
                'properties': {'provisioningState': 'Succeeded', 'hostResourceId': self.bridge_id.upper(),
                               'clusterExtensionIds': [self.extension_id], 'namespace': 'custom-location'},
            },
            'vcenter': {
                'id': self.vcenter_id, 'location': 'westus', 'extendedLocation': {'name': self.location_id},
                'properties': {'provisioningState': 'Succeeded', 'fqdn': self.config['vCenterFQDN'], 'port': 443},
            },
        }
        self.extension = {'id': self.extension_id, 'name': 'azure-vmwareoperator', 'extensionType': 'Microsoft.AVS',
                          'releaseTrain': 'stable', 'provisioningState': 'Succeeded'}
        config = self.config.copy()
        self.setup = ApplianceSetup(config, ArcVMwareResources(config), isAutomated=True)

    def test_creates_only_missing_stages(self):
        stages = [('k8s-extension', 'create'), ('customlocation', 'create'), ('vcenter', 'connect')]
        for completed in range(len(stages) + 1):
            with self.subTest(completed=completed), ExitStack() as stack:
                available = ['bridge', *['custom-location', 'vcenter'][:max(0, completed - 1)]]
                writes = []

                def az(*args):
                    if args[:2] == ('arcappliance', 'show'):
                        return json.dumps(self.resources['bridge']), 0
                    if args[:2] == ('resource', 'list'):
                        name = args[args.index('--name') + 1].strip('"')
                        return json.dumps([dict(self.resources[name], name=name)] if name in available else []), 0
                    if args[:2] == ('k8s-extension', 'list'):
                        return json.dumps([self.extension] if completed else []), 0
                    operation = args[1:3] if args[0] == 'connectedvmware' else args[:2]
                    if operation in stages:
                        writes.append(operation)
                        return '{}', 0
                    if args[:2] == ('k8s-extension', 'show'):
                        return json.dumps(self.extension), 0
                    if args[:2] == ('customlocation', 'show'):
                        return json.dumps(self.resources['custom-location']), 0
                    if args[:3] == ('connectedvmware', 'vcenter', 'show'):
                        return json.dumps(self.resources['vcenter']), 0
                    self.fail(f'Unexpected Azure CLI command: {args[:3]}')

                for module in ('_appliance_setup', '_arcvmware_resources', '_azure_resource_validations'):
                    stack.enter_context(patch(f'pkgs.{module}.az_cli', side_effect=az))

                def show_resource(*args):
                    resource_id = args[args.index('--ids') + 1].strip('"')
                    resource = next(r for r in self.resources.values() if r['id'] == resource_id)
                    return json.dumps(resource), '', 0

                stack.enter_context(patch(
                    'pkgs._azure_resource_validations.az_cli_with_error_output', side_effect=show_resource))
                deploy = stack.enter_context(patch.object(self.setup, '_deploy_and_create_appliance'))

                self.assertEqual(self.setup.create(), self.vcenter_id)
                self.assertEqual(writes, stages[completed:])
                deploy.assert_not_called()

    @patch('pkgs._azure_resource_validations.az_cli', return_value=(None, 1))
    def test_lookup_failure_does_not_trigger_create(self, _az):
        with ExitStack() as stack:
            stack.enter_context(patch.object(self.setup, '_set_default_subscription'))
            deploy = stack.enter_context(patch.object(self.setup, '_deploy_and_create_appliance'))
            delete = stack.enter_context(patch.object(self.setup, 'delete'))
            with self.assertRaisesRegex(AzCommandError, 'Could not look up Azure resource bridge'):
                self.setup.check_resource_health()
            deploy.assert_not_called()
            delete.assert_not_called()

    def test_offboard_skips_vcenter_only_when_arm_read_reports_not_found(self):
        for code in ('ResourceNotFound', 'AuthorizationFailed'):
            with self.subTest(code=code), ExitStack() as stack:
                # ARM lists the vCenter, but the subsequent resource show fails.
                listed = json.dumps([{'name': 'vcenter', 'id': self.vcenter_id}])
                lookup = stack.enter_context(patch(
                    'pkgs._azure_resource_validations.az_cli', side_effect=[(listed, 0), ('[]', 0)]))
                stderr = f'ERROR: ({code}) Could not read vCenter.\r\nCode: {code}\r\n'.encode()
                stack.enter_context(patch(
                    'pkgs._az_cli.subprocess.run', return_value=CompletedProcess('az', 1, b'', stderr)))
                delete = stack.enter_context(patch('pkgs._arcvmware_resources.az_cli'))

                if code == 'ResourceNotFound':
                    self.setup._arc_vmware_resources.delete()
                    self.assertEqual(lookup.call_count, 2)
                else:
                    with self.assertRaisesRegex(AzCommandError, 'AuthorizationFailed'):
                        self.setup._arc_vmware_resources.delete()
                delete.assert_not_called()

    def test_one_unhealthy_resource_is_enough_to_request_a_rebuild(self):
        unhealthy = {
            'bridge': ('status', 'Offline'),
            'extension': ('provisioningState', 'Failed'),
            'custom-location': ('provisioningState', 'Failed'),
            'vcenter': ('provisioningState', 'Failed'),
        }
        for name, (field, value) in unhealthy.items():
            with self.subTest(name=name), ExitStack() as stack:
                self.setUp()
                properties = self.extension if name == 'extension' else self.resources[name]['properties']
                properties[field] = value
                lookup = lambda _config, _type, resource: self.resources[resource]
                stack.enter_context(patch('pkgs._appliance_setup._find_arm_resource', side_effect=lookup))
                stack.enter_context(patch('pkgs._arcvmware_resources._find_arm_resource', side_effect=lookup))
                stack.enter_context(patch.object(self.setup, '_find_vmware_extension', return_value=self.extension))
                stack.enter_context(patch.object(self.setup, '_set_default_subscription'))
                delete = stack.enter_context(patch.object(self.setup, 'delete'))

                self.assertEqual(self.setup.check_resource_health(), (False, True))
                delete.assert_not_called()

    def test_health_distinguishes_complete_and_incomplete_deployments(self):
        for missing in (None, 'bridge', 'extension', 'custom-location', 'vcenter', 'all'):
            with self.subTest(missing=missing), ExitStack() as stack:
                available = {name: resource for name, resource in self.resources.items()
                             if missing not in (name, 'all')}
                lookup = lambda _config, _type, resource: available.get(resource)
                extension = None if missing == 'extension' else self.extension
                stack.enter_context(patch('pkgs._appliance_setup._find_arm_resource', side_effect=lookup))
                stack.enter_context(patch('pkgs._arcvmware_resources._find_arm_resource', side_effect=lookup))
                stack.enter_context(patch.object(self.setup, '_find_vmware_extension', return_value=extension))
                stack.enter_context(patch.object(self.setup, '_set_default_subscription'))

                self.assertEqual(self.setup.check_resource_health(), (missing is None, missing != 'all'))

    def test_onboard_only_rebuilds_after_full_offboard_succeeds(self):
        config = dict(self.config, register=True, isStatic=False)
        customer = SimpleNamespace(customer_resource=object())
        onboard = [call.env.setup(), call.create(), call.register(customer.customer_resource, self.vcenter_id)]
        offboard = [call.deregister(customer.customer_resource), call.delete()]
        cases = (
            ('complete', True, (True, True), []),
            ('first onboard', False, (False, False), onboard),
            ('partial without registration', False, (False, True), [call.delete()] + onboard),
            ('partial with registration', True, (False, True), offboard + onboard),
            ('only registration remains', True, (False, False), offboard + onboard),
            ('offboard fails', True, (False, True), offboard),
        )
        for case, registered, health, expected in cases:
            with self.subTest(case=case), ExitStack() as stack:
                actions = Mock()
                actions.health.return_value = health
                actions.create.return_value = self.vcenter_id
                if case == 'offboard fails':
                    actions.delete.side_effect = AzCommandError('Offboarding failed')
                for name, action in (
                        ('check_resource_health', actions.health), ('delete', actions.delete),
                        ('create', actions.create), ('check_if_provider_is_registered', Mock())):
                    stack.enter_context(patch.object(self.setup, name, action))
                stack.enter_context(patch('run.ApplianceSetup', return_value=self.setup))
                stack.enter_context(patch('run._is_registered_with_private_cloud', return_value=registered))
                stack.enter_context(patch('run.deregister_from_private_cloud', actions.deregister))
                stack.enter_context(patch('run.register_with_private_cloud', actions.register))
                stack.enter_context(patch('run.NSXOrchestor'))
                stack.enter_context(patch('run.SegmentConverter'))
                stack.enter_context(patch('run.VMwareEnvSetup', return_value=actions.env))

                if case == 'offboard fails':
                    with self.assertRaisesRegex(AzCommandError, 'Offboarding failed'):
                        _onboard(config, customer, True)
                else:
                    _onboard(config, customer, True)
                self.assertEqual(actions.mock_calls, [call.health()] + expected)

    def test_full_offboard_deletes_all_components_in_dependency_order(self):
        cases = (
            ('all present', True, False, None, None),
            ('bridge already gone', False, False, None, None),
            ('appliance delete fails', True, False, AzCommandError('arcappliance delete command failed.'),
             (AzCommandError, 'arcappliance delete command failed')),
            ('appliance still reachable', True, True, None, (InvalidState, 'still reachable after offboarding')),
        )
        for case, bridge_exists, endpoint_reachable, delete_error, raises in cases:
            with self.subTest(case=case), ExitStack() as stack:
                self.setUp()
                actions = Mock()
                actions.appliance.side_effect = delete_error or (lambda: self.resources.pop('bridge', None))
                actions.vcenter.side_effect = lambda: self.resources.pop('vcenter')
                actions.location.side_effect = lambda: self.resources.pop('custom-location')
                if not bridge_exists:
                    del self.resources['bridge']
                lookup = lambda _config, _type, resource: self.resources.get(resource)
                stack.enter_context(patch('pkgs._appliance_setup._find_arm_resource', side_effect=lookup))
                stack.enter_context(patch('pkgs._arcvmware_resources._find_arm_resource', side_effect=lookup))
                for name in ('_set_default_subscription', '_create_template_files', '_update_local_yaml_with_user_config'):
                    stack.enter_context(patch.object(self.setup, name))
                stack.enter_context(patch.object(self.setup, '_find_vmware_extension', return_value=self.extension))
                stack.enter_context(patch.object(self.setup, '_delete_vmware_extension', actions.extension))
                stack.enter_context(patch.object(self.setup, '_delete_appliance', actions.appliance))
                stack.enter_context(patch.object(
                    self.setup, '_check_if_apiserver_is_reachable', return_value=endpoint_reachable))
                stack.enter_context(patch.object(self.setup._arc_vmware_resources, '_delete_vcenter', actions.vcenter))
                stack.enter_context(patch.object(self.setup._arc_vmware_resources, '_delete_cl', actions.location))

                if raises:
                    with self.assertRaisesRegex(*raises):
                        self.setup.delete()
                else:
                    self.setup.delete()
                expected = [call.vcenter(), call.location()]
                if bridge_exists:
                    expected += [call.extension(), call.appliance()]
                self.assertEqual(actions.mock_calls, expected)

    @patch('pkgs._arcvmware_resources._find_arm_resource')
    def test_conflicting_custom_location_does_not_get_overwritten(self, lookup):
        location = self.resources['custom-location']
        location['properties']['hostResourceId'] = '/different/bridge'
        lookup.return_value = location
        with patch('pkgs._arcvmware_resources.az_cli') as az:
            with self.assertRaisesRegex(InvalidState, 'does not match'):
                self.setup._arc_vmware_resources.create(self.bridge_id, self.extension_id)
            az.assert_not_called()

    def test_reachable_appliance_registers_without_repeating_prepare_or_deploy(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            self.setup._temp_dir = directory
            stack.enter_context(patch.object(self.setup, '_check_if_apiserver_is_reachable', return_value=True))
            az = stack.enter_context(patch('pkgs._appliance_setup.az_cli', side_effect=[
                ('{}', 0), (json.dumps({'id': self.bridge_id}), 0),
            ]))

            self.assertEqual(self.setup._deploy_and_create_appliance(), self.bridge_id)
            self.assertEqual([call.args[:2] for call in az.call_args_list],
                             [('arcappliance', 'create'), ('arcappliance', 'show')])

    @patch('run.ArcAddOnRetriever')
    def test_existing_addon_must_be_succeeded_and_target_same_vcenter(self, retriever):
        retrieve = retriever.return_value.retrieve_data
        retrieve.return_value = None
        self.assertFalse(_is_registered_with_private_cloud(self.config, None))
        properties = {'vCenter': self.vcenter_id.upper(), 'provisioningState': 'Succeeded'}
        retrieve.return_value = {'id': '/addon', 'properties': properties}
        self.assertTrue(_is_registered_with_private_cloud(self.config, None))
        properties['provisioningState'] = 'Building'
        with self.assertRaisesRegex(InvalidState, 'Building'):
            _is_registered_with_private_cloud(self.config, None)
        properties['vCenter'] = '/different/vcenter'
        with self.assertRaisesRegex(InvalidInputError, 'different vCenter'):
            _is_registered_with_private_cloud(self.config, None)
