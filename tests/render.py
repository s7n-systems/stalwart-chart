"""Render checks: python3 tests/render.py (requires Helm and PyYAML)."""
from pathlib import Path
import json
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def render(values=None, succeeds=True, raw_defaults=False):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'values.yaml'
        settings = dict(values or {})
        # Unrelated scenarios explicitly preserve the BlobStore; test S3 defaults separately.
        if not raw_defaults and 'dataStore' not in settings:
            settings['dataStore'] = {'backend': 'rocksdb'}
        if not raw_defaults and 'blobStore' not in settings:
            settings['blobStore'] = {'backend': 'existing'}
        # Console logging is provisioned by default too; test it separately.
        if not raw_defaults and 'logging' not in settings:
            settings['logging'] = {'console': {'enabled': False}}
        path.write_text(yaml.safe_dump(settings))
        result = subprocess.run(['helm', 'template', 'stalwart', str(ROOT), '--namespace', 'mail', '-f', str(path)], capture_output=True, text=True)
    if not succeeds:
        assert result.returncode != 0, 'Expected invalid values to be rejected'
        return result.stderr
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def workload(docs):
    return next(doc for doc in docs if doc['kind'] == 'StatefulSet')


def plan_lines(docs):
    planmap = next((doc for doc in docs if doc['kind'] == 'ConfigMap' and doc['metadata']['name'].endswith('-provisioning')), None)
    if planmap is None:
        return []
    return [json.loads(line) for line in planmap['data']['plan.ndjson'].strip().splitlines()]


class ChartChecks(unittest.TestCase):
    def test_environment_override_precedence(self):
        ref = {'secretKeyRef': {'name': 'custom', 'key': 'password'}}
        docs = render({'role': 'imap', 'recoveryAdmin': {'enabled': True, 'existingSecret': 'admin'},
                       'extraEnv': {'STALWART_ROLE': 'map', 'STALWART_RECOVERY_ADMIN': 'map'},
                       'extraEnvVars': [{'name': 'STALWART_RECOVERY_ADMIN', 'valueFrom': ref},
                                        {'name': 'BASE', 'value': 'base'},
                                        {'name': 'STALWART_ROLE', 'value': '$(BASE)'}]})
        env = workload(docs)['spec']['template']['spec']['containers'][0]['env']
        names = [e['name'] for e in env]
        self.assertEqual(len(names), len(set(names)))
        entries = {e['name']: e for e in env}
        self.assertEqual(entries['STALWART_RECOVERY_ADMIN'], {'name': 'STALWART_RECOVERY_ADMIN', 'valueFrom': ref})
        self.assertEqual(entries['STALWART_ROLE']['value'], '$(BASE)')
        self.assertLess(names.index('BASE'), names.index('STALWART_ROLE'))
        mapped = workload(render({'role': 'imap', 'extraEnv': {'STALWART_ROLE': 'map'}}))
        self.assertIn({'name': 'STALWART_ROLE', 'value': 'map'}, mapped['spec']['template']['spec']['containers'][0]['env'])

    def test_duplicate_environment_names_rejected(self):
        error = render({'extraEnvVars': [{'name': 'DUP', 'value': 'one'}, {'name': 'DUP', 'value': 'two'}]}, succeeds=False)
        self.assertIn('duplicate variable', error)

    def test_monitor_namespace_override_is_rejected(self):
        error = render({'metrics': {'enabled': True, 'serviceMonitor': {'enabled': True, 'namespace': 'monitoring'}}}, succeeds=False)
        self.assertIn('namespace', error)

    def test_security_and_internal_management(self):
        docs = render({'service': {'type': 'LoadBalancer'}})
        pod = workload(docs)['spec']['template']['spec']
        container = pod['containers'][0]
        self.assertFalse(pod['automountServiceAccountToken'])
        self.assertTrue(pod['securityContext']['runAsNonRoot'])
        self.assertNotIn('enabled', pod['securityContext'])
        security = container['securityContext']
        self.assertFalse(security['allowPrivilegeEscalation'])
        self.assertTrue(security['readOnlyRootFilesystem'])
        self.assertEqual(security['capabilities'], {'drop': ['ALL'], 'add': ['NET_BIND_SERVICE']})
        services = {doc['metadata']['name']: doc['spec'] for doc in docs if doc['kind'] == 'Service'}
        self.assertEqual(services['stalwart-management']['type'], 'ClusterIP')
        self.assertNotIn('mgmt', [port['name'] for port in services['stalwart']['ports']])
        self.assertEqual(services['stalwart']['externalTrafficPolicy'], 'Local')
        self.assertEqual(container['startupProbe']['failureThreshold'], 60)

    def test_metadata_preserves_selectors_and_annotation_precedence(self):
        docs = render({'additionalLabels': {'team': 'mail', 'app.kubernetes.io/name': 'wrong'}, 'podLabels': {'zone': 'a', 'app.kubernetes.io/instance': 'wrong'}, 'additionalAnnotations': {'owner': 'global'}, 'service': {'annotations': {'owner': 'service'}}, 'podAnnotations': {'checksum/config': 'wrong', 'owner': 'pod'}})
        statefulset = workload(docs)
        pod = statefulset['spec']['template']
        selector = statefulset['spec']['selector']['matchLabels']
        for key, value in selector.items():
            self.assertEqual(pod['metadata']['labels'][key], value)
        self.assertEqual(pod['metadata']['labels']['team'], 'mail')
        self.assertEqual(pod['metadata']['labels']['zone'], 'a')
        self.assertNotEqual(pod['metadata']['annotations']['checksum/config'], 'wrong')
        for service in [doc for doc in docs if doc['kind'] == 'Service']:
            for key, value in service['spec']['selector'].items():
                self.assertEqual(pod['metadata']['labels'][key], value)
        self.assertEqual(pod['metadata']['labels']['app.kubernetes.io/component'], 'server')
        main = next(doc for doc in docs if doc['kind'] == 'Service' and doc['metadata']['name'] == 'stalwart')
        self.assertEqual(main['metadata']['annotations']['owner'], 'service')

    def test_disabled_options_and_external_store(self):
        docs = render({'config': {'@type': 'PostgreSql', 'host': 'db'}, 'replicaCount': 2, 'coordinator': {'externallyManaged': True}, 'persistence': {'enabled': False}, 'service': {'enabled': False}, 'serviceAccount': {'create': False, 'name': 'existing'}, 'podSecurityContext': {'enabled': False}, 'containerSecurityContext': {'enabled': False}, 'startupProbe': {'enabled': False}, 'livenessProbe': {'enabled': False}, 'readinessProbe': {'enabled': False}, 'existingSecret': 'credentials'})
        statefulset = workload(docs)
        pod = statefulset['spec']['template']['spec']
        container = pod['containers'][0]
        self.assertEqual(pod['serviceAccountName'], 'existing')
        self.assertNotIn('ServiceAccount', [doc['kind'] for doc in docs])
        self.assertNotIn('volumeClaimTemplates', statefulset['spec'])
        self.assertIn({'name': 'data', 'emptyDir': {}}, pod['volumes'])
        self.assertNotIn('securityContext', pod)
        for field in ['securityContext', 'startupProbe', 'livenessProbe', 'readinessProbe']:
            self.assertNotIn(field, container)
        self.assertEqual(container['envFrom'], [{'secretRef': {'name': 'credentials'}}])

    def test_recovery_ports_and_pull_secrets(self):
        docs = render({'recoveryMode': {'enabled': True, 'port': 9090}, 'global': {'imageRegistry': 'mirror.example', 'imagePullSecrets': ['registry']}, 'image': {'digest': 'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'pullSecrets': ['registry']}})
        pod = workload(docs)['spec']['template']['spec']
        container = pod['containers'][0]
        self.assertEqual(container['image'], 'mirror.example/stalwartlabs/stalwart@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa')
        self.assertEqual(pod['imagePullSecrets'], [{'name': 'registry'}])
        self.assertEqual(next(port['containerPort'] for port in container['ports'] if port['name'] == 'mgmt'), 9090)
        self.assertEqual(next(doc for doc in docs if doc['kind'] == 'Service' and doc['metadata']['name'].endswith('-headless'))['spec']['ports'][0]['port'], 9090)

    def test_service_to_container_port_mapping(self):
        docs = render({'service': {'ports': {'smtp': {'port': 25, 'containerPort': 1025, 'protocol': 'TCP'}}}})
        container = workload(docs)['spec']['template']['spec']['containers'][0]
        ports = {port['name']: port for port in container['ports']}
        main = next(doc for doc in docs if doc['kind'] == 'Service' and doc['metadata']['name'] == 'stalwart')
        for port in main['spec']['ports']:
            self.assertIn(port['targetPort'], ports)
            self.assertEqual(port['protocol'], ports[port['targetPort']]['protocol'])
        self.assertEqual(ports['smtp']['containerPort'], 1025)
        self.assertEqual(next(port['port'] for port in main['spec']['ports'] if port['name'] == 'smtp'), 25)
        for values in [
            {'service': {'ports': {'smtp': 25}}},
            {'service': {'ports': {'smtp': {'containerPort': 0}}}},
            {'service': {'ports': {'mgmt': {'port': 8080, 'containerPort': 8080, 'protocol': 'TCP'}}}},
        ]:
            with self.subTest(values=values):
                render(values, succeeds=False)

    def test_domain_derived_ingress_hosts(self):
        docs = render({'domain': 'example.org', 'ingress': {'enabled': True}, 'webmail': {'enabled': True, 'ingress': {'enabled': True}, 'adminPassword': {'value': 'x'}}})
        main = next(doc for doc in docs if doc['kind'] == 'Ingress' and doc['metadata']['name'] == 'stalwart')
        self.assertEqual(main['spec']['rules'][0]['host'], 'mail.example.org')
        webmail = next(doc for doc in docs if doc['kind'] == 'Ingress' and doc['metadata']['name'] == 'stalwart-webmail')
        self.assertEqual(webmail['spec']['rules'][0]['host'], 'webmail.example.org')

        # Explicit hosts still take priority over the domain default.
        docs = render({
            'domain': 'example.org',
            'ingress': {'enabled': True, 'hosts': [{'host': 'custom.other.org', 'paths': [{'path': '/', 'pathType': 'Prefix', 'portName': 'https'}]}]},
            'webmail': {'enabled': True, 'ingress': {'enabled': True, 'host': 'custom-webmail.other.org'}, 'adminPassword': {'value': 'x'}},
        })
        main = next(doc for doc in docs if doc['kind'] == 'Ingress' and doc['metadata']['name'] == 'stalwart')
        self.assertEqual(main['spec']['rules'][0]['host'], 'custom.other.org')
        webmail = next(doc for doc in docs if doc['kind'] == 'Ingress' and doc['metadata']['name'] == 'stalwart-webmail')
        self.assertEqual(webmail['spec']['rules'][0]['host'], 'custom-webmail.other.org')

        for invalid in [
            {'ingress': {'enabled': True}},
            {'webmail': {'enabled': True, 'ingress': {'enabled': True}}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_gateway_routes(self):
        default = render()
        self.assertFalse(any(doc['kind'] in ['HTTPRoute', 'TCPRoute'] for doc in default))
        values = {'service': {'ports': {'http': {'port': 8081, 'containerPort': 8081, 'protocol': 'TCP'}, 'smtp': {'port': 2525, 'containerPort': 1025}}}, 'gatewayAPI': {'httpRoute': {'enabled': True, 'backend': 'mail', 'parentRefs': [{'name': 'web', 'namespace': 'infra', 'sectionName': 'https'}], 'hostnames': ['mail.example.org']}, 'tcpRoutes': {'smtp': {'parentRefs': [{'name': 'mail', 'sectionName': 'smtp'}]}}}}
        docs = render(values)
        http = next(doc for doc in docs if doc['kind'] == 'HTTPRoute')
        tcp = next(doc for doc in docs if doc['kind'] == 'TCPRoute')
        self.assertEqual(http['spec']['rules'][0]['backendRefs'][0]['port'], 8081)
        self.assertEqual(http['spec']['parentRefs'][0]['namespace'], 'infra')
        self.assertEqual(http['spec']['hostnames'], ['mail.example.org'])
        self.assertEqual(tcp['spec']['rules'][0]['backendRefs'][0]['port'], 2525)
        self.assertEqual(tcp['apiVersion'], 'gateway.networking.k8s.io/v1')
        # Default backend: the management Service's plain HTTP listener, even without the mail Service.
        route = next(doc for doc in render({'service': {'enabled': False}, 'gatewayAPI': {'httpRoute': {'enabled': True, 'parentRefs': [{'name': 'web'}]}}}) if doc['kind'] == 'HTTPRoute')
        self.assertEqual(route['spec']['rules'][0]['backendRefs'], [{'name': 'stalwart-management', 'port': 8080}])
        self.assertNotIn('timeouts', route['spec']['rules'][0])
        # Timeouts for long-held requests such as Exchange ActiveSync Ping.
        route = next(doc for doc in render({'gatewayAPI': {'httpRoute': {'enabled': True, 'parentRefs': [{'name': 'web'}], 'timeouts': {'request': '3660s'}}}}) if doc['kind'] == 'HTTPRoute')
        self.assertEqual(route['spec']['rules'][0]['timeouts'], {'request': '3660s'})
        values['gatewayAPI']['tcpRouteApiVersion'] = 'gateway.networking.k8s.io/v1alpha2'
        self.assertEqual(next(doc for doc in render(values) if doc['kind'] == 'TCPRoute')['apiVersion'], 'gateway.networking.k8s.io/v1alpha2')
        for invalid in [
            {'gatewayAPI': {'httpRoute': {'enabled': True}}},
            {'gatewayAPI': {'httpRoute': {'enabled': True, 'parentRefs': [{'name': 'web'}], 'timeouts': {'request': '1 hour'}}}},
            {'gatewayAPI': {'httpRoute': {'enabled': True, 'parentRefs': [{'name': 'web'}], 'timeouts': {'idle': '60s'}}}},
            {'gatewayAPI': {'tcpRoutes': {'smtp': {'parentRefs': []}}}},
            {'gatewayAPI': {'tcpRoutes': {'unknown': {'parentRefs': [{'name': 'mail'}]}}}},
            {'service': {'enabled': False}, 'gatewayAPI': {'httpRoute': {'enabled': True, 'backend': 'mail', 'parentRefs': [{'name': 'web'}]}}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_webmail_gateway_route(self):
        docs = render({'webmail': {'enabled': True, 'adminPassword': {'value': 'x'}}})
        self.assertFalse(any(doc['kind'] == 'HTTPRoute' for doc in docs))

        docs = render({
            'domain': 'example.org',
            'webmail': {
                'enabled': True,
                'adminPassword': {'value': 'x'},
                'gatewayAPI': {'httpRoute': {'enabled': True, 'parentRefs': [{'name': 'mail-gateway', 'namespace': 'infra'}]}},
            },
        })
        route = next(doc for doc in docs if doc['kind'] == 'HTTPRoute' and doc['metadata']['name'] == 'stalwart-webmail')
        self.assertEqual(route['spec']['hostnames'], ['webmail.example.org'])
        self.assertEqual(route['spec']['parentRefs'][0], {'name': 'mail-gateway', 'namespace': 'infra'})
        self.assertEqual(route['spec']['rules'][0]['backendRefs'][0], {'name': 'stalwart-webmail', 'port': 3000})

        # Explicit hostnames override the domain default.
        docs = render({
            'domain': 'example.org',
            'webmail': {
                'enabled': True,
                'adminPassword': {'value': 'x'},
                'gatewayAPI': {'httpRoute': {'enabled': True, 'parentRefs': [{'name': 'gw'}], 'hostnames': ['custom-webmail.other.org']}},
            },
        })
        route = next(doc for doc in docs if doc['kind'] == 'HTTPRoute')
        self.assertEqual(route['spec']['hostnames'], ['custom-webmail.other.org'])

        for invalid in [
            {'webmail': {'gatewayAPI': {'httpRoute': {'enabled': True, 'parentRefs': [{'name': 'gw'}]}}}},
            {'webmail': {'enabled': True, 'adminPassword': {'value': 'x'}, 'gatewayAPI': {'httpRoute': {'enabled': True}}}},
            {'webmail': {'enabled': True, 'adminPassword': {'value': 'x'}, 'gatewayAPI': {'httpRoute': {'enabled': True, 'parentRefs': [{'name': 'gw'}]}}}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_autoscaling_and_anti_affinity(self):
        # Off by default: no HPA, static replicas, no affinity.
        docs = render()
        self.assertFalse(any(doc['kind'] == 'HorizontalPodAutoscaler' for doc in docs))
        spec = workload(docs)['spec']
        self.assertEqual(spec['replicas'], 1)
        self.assertNotIn('affinity', spec['template']['spec'])

        # Enabled: HPA targets the StatefulSet and replicas is omitted so
        # helm upgrade cannot fight the autoscaler.
        docs = render({'dataStore': {'backend': 'postgresql', 'postgresql': {'host': 'db', 'password': 'x'}}, 'coordinator': {'externallyManaged': True}, 'autoscaling': {'enabled': True, 'minReplicas': 2, 'maxReplicas': 6, 'targetMemoryUtilizationPercentage': 70}})
        hpa = next(doc for doc in docs if doc['kind'] == 'HorizontalPodAutoscaler' and doc['metadata']['name'] == 'stalwart')
        self.assertEqual(hpa['spec']['scaleTargetRef'], {'apiVersion': 'apps/v1', 'kind': 'StatefulSet', 'name': 'stalwart'})
        self.assertEqual((hpa['spec']['minReplicas'], hpa['spec']['maxReplicas']), (2, 6))
        self.assertEqual({m['resource']['name'] for m in hpa['spec']['metrics']}, {'cpu', 'memory'})
        self.assertNotIn('replicas', workload(docs)['spec'])

        # Custom metrics replace the convenience targets.
        custom = [{'type': 'Pods', 'pods': {'metric': {'name': 'connections'}, 'target': {'type': 'AverageValue', 'averageValue': '100'}}}]
        docs = render({'dataStore': {'backend': 'postgresql', 'postgresql': {'host': 'db', 'password': 'x'}}, 'coordinator': {'externallyManaged': True}, 'autoscaling': {'enabled': True, 'metrics': custom}})
        hpa = next(doc for doc in docs if doc['kind'] == 'HorizontalPodAutoscaler')
        self.assertEqual(hpa['spec']['metrics'], custom)

        # Anti-affinity presets, and explicit affinity wins.
        soft = workload(render({'podAntiAffinityPreset': 'soft'}))['spec']['template']['spec']['affinity']['podAntiAffinity']
        self.assertIn('preferredDuringSchedulingIgnoredDuringExecution', soft)
        hard = workload(render({'podAntiAffinityPreset': 'hard'}))['spec']['template']['spec']['affinity']['podAntiAffinity']
        self.assertEqual(hard['requiredDuringSchedulingIgnoredDuringExecution'][0]['topologyKey'], 'kubernetes.io/hostname')
        explicit = {'nodeAffinity': {'requiredDuringSchedulingIgnoredDuringExecution': {'nodeSelectorTerms': []}}}
        affinity = workload(render({'podAntiAffinityPreset': 'hard', 'affinity': explicit}))['spec']['template']['spec']['affinity']
        self.assertEqual(affinity, explicit)

        for invalid in [
            {'autoscaling': {'enabled': True, 'minReplicas': 5, 'maxReplicas': 2}},
            {'autoscaling': {'enabled': True, 'targetCPUUtilizationPercentage': None}},
            {'autoscaling': {'enabled': True}},  # default rocksdb + maxReplicas 5
            {'autoscaling': {'enabled': True, 'targetCPUUtilizationPercentage': 80}, 'resources': {'requests': {'cpu': None}}, 'dataStore': {'backend': 'postgresql', 'postgresql': {'host': 'db', 'password': 'x'}}},
            {'podAntiAffinityPreset': 'bogus'},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_coordinator_provisioning(self):
        base = {'provisioning': {'existingSecret': 'admin'}}

        # Default: untouched, and no Job unless something else needs it.
        self.assertFalse(any(line['object'] == 'Coordinator' for line in plan_lines(render(base))))

        redis = {'type': 'redis', 'redis': {'url': 'redis://redis:6379'}}

        def coordinator(values):
            docs = render({**base, 'inMemoryStore': redis, 'coordinator': values})
            return next(line for line in plan_lines(docs) if line['object'] == 'Coordinator'), docs

        # Stalwart refuses a coordinator without a shared in-memory store, so the
        # store is applied first.
        objects = [line['object'] for line in plan_lines(coordinator({'type': 'nats', 'nats': {'hosts': ['nats:4222']}})[1])]
        self.assertLess(objects.index('InMemoryStore'), objects.index('Coordinator'))
        line = next(line for line in plan_lines(coordinator({'type': 'nats', 'nats': {'hosts': ['nats:4222']}})[1]) if line['object'] == 'InMemoryStore')
        self.assertEqual(line, {'@type': 'update', 'object': 'InMemoryStore', 'value': {'@type': 'Redis', 'url': 'redis://redis:6379'}})

        # NATS with an existing Secret: Set fields use the object-of-true encoding
        # and the password reaches the server through an env var reference.
        line, docs = coordinator({'type': 'nats', 'nats': {'hosts': ['nats:4222', 'nats2:4222'], 'existingSecret': 'nats-auth', 'passwordSecretKey': 'pw'}})
        self.assertEqual(line['@type'], 'update')
        self.assertEqual(line['value'], {
            '@type': 'Nats',
            'hosts': {'nats:4222': True, 'nats2:4222': True},
            'useTls': False,
            'authUsername': 'stalwart',
            'authSecret': {'@type': 'EnvironmentVariable', 'variableName': 'STALWART_NATS_PASSWORD'},
            'credentials': {'@type': 'None'},
        })
        env = {e['name']: e for e in workload(docs)['spec']['template']['spec']['containers'][0]['env']}
        self.assertEqual(env['STALWART_NATS_PASSWORD']['valueFrom']['secretKeyRef'], {'name': 'nats-auth', 'key': 'pw'})

        # Plain-value fallback goes through the chart-managed Secret.
        line, docs = coordinator({'type': 'nats', 'nats': {'hosts': ['nats:4222'], 'password': 'p'}})
        env = {e['name']: e for e in workload(docs)['spec']['template']['spec']['containers'][0]['env']}
        self.assertEqual(env['STALWART_NATS_PASSWORD']['valueFrom']['secretKeyRef'], {'name': 'stalwart-env', 'key': 'natsPassword'})
        self.assertEqual(next(d for d in docs if d['kind'] == 'Secret' and d['metadata']['name'] == 'stalwart-env')['stringData'], {'natsPassword': 'p'})

        # No credentials: authSecret None, no env var.
        line, docs = coordinator({'type': 'nats', 'nats': {'hosts': ['nats:4222']}})
        self.assertEqual(line['value']['authSecret'], {'@type': 'None'})
        env = [e['name'] for e in workload(docs)['spec']['template']['spec']['containers'][0]['env'] or []]
        self.assertNotIn('STALWART_NATS_PASSWORD', env)

        self.assertEqual(coordinator({'type': 'redis', 'redis': {'url': 'redis://redis:6379'}})[0]['value'], {'@type': 'Redis', 'url': 'redis://redis:6379'})
        self.assertEqual(coordinator({'type': 'kafka', 'kafka': {'hosts': ['k:9092']}})[0]['value'], {'@type': 'Kafka', 'hosts': {'k:9092': True}, 'groupId': 'stalwart'})
        self.assertEqual(coordinator({'type': 'zenoh', 'zenoh': {'config': '{ mode: peer }'}})[0]['value'], {'@type': 'Zenoh', 'config': '{ mode: peer }'})

        for invalid in [
            {'inMemoryStore': redis, 'coordinator': {'type': 'nats'}},
            {'inMemoryStore': redis, 'coordinator': {'type': 'redis'}},
            {'inMemoryStore': redis, 'coordinator': {'type': 'kafka', 'kafka': {'hosts': []}}},
            {'inMemoryStore': redis, 'coordinator': {'type': 'zenoh'}},
            {'inMemoryStore': redis, 'coordinator': {'type': 'bogus'}},
            {'inMemoryStore': redis, 'coordinator': {'type': 'redis', 'redis': {'url': 'redis://r'}}, 'provisioning': {}},  # no admin credential
            {'coordinator': {'type': 'nats', 'nats': {'hosts': ['nats:4222']}}},  # no shared in-memory store
            {'inMemoryStore': {'type': 'redis'}},  # no URL
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_dual_stack_services(self):
        docs = render()
        main = next(d for d in docs if d['kind'] == 'Service' and d['metadata']['name'] == 'stalwart')
        self.assertNotIn('ipFamilyPolicy', main['spec'])
        self.assertNotIn('ipFamilies', main['spec'])

        docs = render({'service': {'ipFamilyPolicy': 'PreferDualStack', 'ipFamilies': ['IPv4', 'IPv6']}, 'webmail': {'enabled': True, 'service': {'ipFamilyPolicy': 'RequireDualStack', 'ipFamilies': ['IPv6', 'IPv4']}}})
        main = next(d for d in docs if d['kind'] == 'Service' and d['metadata']['name'] == 'stalwart')
        self.assertEqual((main['spec']['ipFamilyPolicy'], main['spec']['ipFamilies']), ('PreferDualStack', ['IPv4', 'IPv6']))
        webmail = next(d for d in docs if d['kind'] == 'Service' and d['metadata']['name'] == 'stalwart-webmail')
        self.assertEqual((webmail['spec']['ipFamilyPolicy'], webmail['spec']['ipFamilies']), ('RequireDualStack', ['IPv6', 'IPv4']))
        # The headless and management Services are left alone.
        for name in ('stalwart-headless', 'stalwart-management'):
            self.assertNotIn('ipFamilyPolicy', next(d for d in docs if d['kind'] == 'Service' and d['metadata']['name'] == name)['spec'])

        for invalid in [
            {'service': {'ipFamilies': ['IPv4', 'IPv6']}},
            {'service': {'ipFamilyPolicy': 'SingleStack', 'ipFamilies': ['IPv4', 'IPv6']}},
            {'service': {'ipFamilyPolicy': 'Bogus'}},
            {'webmail': {'enabled': True, 'service': {'ipFamilies': ['IPv4', 'IPv6']}}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_pod_management_policy(self):
        self.assertEqual(workload(render())['spec']['podManagementPolicy'], 'OrderedReady')
        self.assertEqual(workload(render({'podManagementPolicy': 'Parallel'}))['spec']['podManagementPolicy'], 'Parallel')
        render({'podManagementPolicy': 'Bogus'}, succeeds=False)

    def test_scaling_safeguards(self):
        postgres = {'dataStore': {'backend': 'postgresql', 'postgresql': {'host': 'db', 'password': 'x'}}}
        external = {**postgres, 'coordinator': {'externallyManaged': True}}

        def budgets(docs):
            return {doc['metadata']['name']: doc['spec'] for doc in docs if doc['kind'] == 'PodDisruptionBudget'}

        # A single replica gets no PDB, so it never blocks node drains.
        self.assertEqual(budgets(render()), {})

        # Multiple replicas, static or autoscaled, get maxUnavailable 1 on the server pods only.
        for scaling in [{'replicaCount': 3}, {'autoscaling': {'enabled': True}}]:
            with self.subTest(scaling=scaling):
                spec = budgets(render({**external, **scaling}))['stalwart']
                self.assertEqual(spec['maxUnavailable'], 1)
                self.assertNotIn('minAvailable', spec)
                self.assertEqual(spec['selector']['matchLabels']['app.kubernetes.io/component'], 'server')
        spec = budgets(render({**external, 'replicaCount': 3, 'pdb': {'minAvailable': '50%'}}))['stalwart']
        self.assertEqual(spec, {**spec, 'minAvailable': '50%'})
        self.assertNotIn('maxUnavailable', spec)
        self.assertEqual(budgets(render({**external, 'replicaCount': 3, 'pdb': {'create': False}})), {})

        # Webmail has its own PDB, selecting only webmail pods.
        webmail = {'enabled': True, 'replicaCount': 2, 'adminPassword': {'value': 'x'}, 'sessionSecret': {'existingSecret': 'webmail-session'}, 'sharedStore': {'existingSecret': 'valkey-url'}}
        spec = budgets(render({'webmail': webmail}))['stalwart-webmail']
        self.assertEqual(spec['maxUnavailable'], 1)
        self.assertEqual(spec['selector']['matchLabels']['app.kubernetes.io/component'], 'webmail')
        self.assertEqual(budgets(render({'webmail': {'enabled': True}})), {})

        # Scale-down removes one pod per five minutes by default; null restores the Kubernetes defaults.
        hpa = next(doc for doc in render({**external, 'autoscaling': {'enabled': True}}) if doc['kind'] == 'HorizontalPodAutoscaler')
        self.assertEqual(hpa['spec']['behavior'], {'scaleDown': {'stabilizationWindowSeconds': 600, 'policies': [{'type': 'Pods', 'value': 1, 'periodSeconds': 300}]}})
        hpa = next(doc for doc in render({**external, 'autoscaling': {'enabled': True, 'behavior': None}}) if doc['kind'] == 'HorizontalPodAutoscaler')
        self.assertNotIn('behavior', hpa['spec'])

        # Multiple replicas need a coordinator, set here or confirmed as configured outside Helm.
        coordinated = {**postgres, 'replicaCount': 3, 'inMemoryStore': {'type': 'redis', 'redis': {'url': 'redis://r'}}, 'coordinator': {'type': 'redis', 'redis': {'url': 'redis://r'}}, 'provisioning': {'existingSecret': 'admin'}}
        render(coordinated)
        for invalid in [
            {**postgres, 'replicaCount': 3},
            {**postgres, 'autoscaling': {'enabled': True}},
            {**coordinated, 'coordinator': {**coordinated['coordinator'], 'externallyManaged': True}},
            {**external, 'replicaCount': 3, 'pdb': {'maxUnavailable': ''}},
            {**external, 'pdb': {'maxUnavailable': 'half'}},
            {'webmail': {**webmail, 'pdb': {'maxUnavailable': ''}}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_defaults_and_hostname(self):
        # Digest-pinned images need no pull on every start.
        docs = render({'provisioning': {'existingSecret': 'admin'}, 'logging': {'console': {'enabled': True}}})
        self.assertEqual(workload(docs)['spec']['template']['spec']['containers'][0]['imagePullPolicy'], 'IfNotPresent')
        job = next(doc for doc in docs if doc['kind'] == 'Job')
        self.assertEqual(job['spec']['template']['spec']['containers'][0]['imagePullPolicy'], 'IfNotPresent')

        # Ingress defaults to the management Service, so TLS ends at the controller.
        ingress = next(doc for doc in render({'domain': 'example.org', 'ingress': {'enabled': True}}) if doc['kind'] == 'Ingress')
        self.assertEqual(ingress['spec']['rules'][0]['http']['paths'][0]['backend']['service'], {'name': 'stalwart-management', 'port': {'name': 'mgmt'}})

        # Webmail with a ReadWriteOnce volume recreates instead of rolling, unless set explicitly.
        webmail = {'enabled': True, 'persistence': {'enabled': True}}
        deployment = next(doc for doc in render({'webmail': webmail}) if doc['kind'] == 'Deployment')
        self.assertEqual(deployment['spec']['strategy'], {'type': 'Recreate'})
        deployment = next(doc for doc in render({'webmail': {**webmail, 'strategy': {'type': 'RollingUpdate'}}}) if doc['kind'] == 'Deployment')
        self.assertEqual(deployment['spec']['strategy'], {'type': 'RollingUpdate'})

        # hostname creates the default domain (Stalwart requires one with it) and sets both in
        # SystemSettings, before any extraPlan lines. No reload: the reconcile Job restarts.
        self.assertFalse(any(line['object'] == 'SystemSettings' for line in plan_lines(render({'provisioning': {'existingSecret': 'admin'}}))))
        extra = {'@type': 'update', 'object': 'Http', 'value': {'clientIpSource': 'xForwardedFor'}}
        lines = plan_lines(render({'hostname': 'mail.example.org', 'domain': 'example.org', 'provisioning': {'existingSecret': 'admin', 'extraPlan': [extra]}}))
        self.assertEqual(lines[-3:], [
            {'@type': 'upsert', 'object': 'Domain', 'matchOn': ['name'], 'value': {'default-domain': {'name': 'example.org'}}},
            {'@type': 'update', 'object': 'SystemSettings', 'value': {'defaultHostname': 'mail.example.org', 'defaultDomainId': '#default-domain'}},
            extra,
        ])
        self.assertFalse(any(line['object'] == 'Action' for line in lines))
        # mailDomain takes precedence over domain.
        lines = plan_lines(render({'hostname': 'mx.example.net', 'domain': 'example.org', 'mailDomain': 'example.net', 'provisioning': {'existingSecret': 'admin'}}))
        self.assertEqual(next(line for line in lines if line['object'] == 'Domain')['value'], {'default-domain': {'name': 'example.net'}})
        # It needs a domain and provisioning credentials like every other provisioned setting.
        render({'hostname': 'mail.example.org', 'provisioning': {'existingSecret': 'admin'}}, succeeds=False)
        render({'hostname': 'mail.example.org', 'domain': 'example.org'}, succeeds=False)

    def test_webmail_shared_store(self):
        def deployment(webmail):
            docs = render({'webmail': {'enabled': True, **webmail}})
            return docs, next(doc for doc in docs if doc['kind'] == 'Deployment')

        def env(dep):
            return {e['name']: e for e in dep['spec']['template']['spec']['containers'][0]['env']}

        # Local mode by default: no store, and Next.js gets a writable cache.
        docs, dep = deployment({})
        self.assertNotIn('REDIS_URL', env(dep))
        mounts = {m['name']: m['mountPath'] for m in dep['spec']['template']['spec']['containers'][0]['volumeMounts']}
        self.assertEqual(mounts['next-cache'], '/app/.next/cache')

        # Existing Secret, plus key prefix.
        session = {'sessionSecret': {'existingSecret': 'session'}}
        _, dep = deployment({**session, 'sharedStore': {'existingSecret': 'valkey-url', 'keyPrefix': 'mail:'}})
        self.assertEqual(env(dep)['REDIS_URL']['valueFrom']['secretKeyRef'], {'name': 'valkey-url', 'key': 'REDIS_URL'})
        self.assertEqual(env(dep)['REDIS_KEY_PREFIX']['value'], 'mail:')

        # Plain URL goes into the chart-managed Secret, never into the pod spec.
        docs, dep = deployment({**session, 'sharedStore': {'url': 'redis://:pw@valkey:6379/0'}})
        self.assertEqual(env(dep)['REDIS_URL']['valueFrom']['secretKeyRef'], {'name': 'stalwart-webmail-env', 'key': 'redisUrl'})
        secret = next(doc for doc in docs if doc['kind'] == 'Secret' and doc['metadata']['name'] == 'stalwart-webmail-env')
        self.assertEqual(secret['stringData']['redisUrl'], 'redis://:pw@valkey:6379/0')
        self.assertNotIn('SHARED_STORE_ALLOW_NO_PASSWORD', env(dep))

        # A store without a password only with the explicit opt-in (Bulwark 1.21.2+).
        _, dep = deployment({**session, 'sharedStore': {'url': 'redis://valkey:6379/0', 'allowNoPassword': True}})
        self.assertEqual(env(dep)['SHARED_STORE_ALLOW_NO_PASSWORD']['value'], 'true')
        deployment({**session, 'sharedStore': {'url': 'rediss://default:pw@valkey:6380'}})
        # An unused fallback URL is not checked: existingSecret takes precedence.
        _, dep = deployment({**session, 'sharedStore': {'existingSecret': 'valkey-url', 'url': 'redis://valkey:6379/0'}})
        self.assertEqual(env(dep)['REDIS_URL']['valueFrom']['secretKeyRef']['name'], 'valkey-url')

        # Several replicas without any volume, and settings sync, with a store.
        multi = {'replicaCount': 3, 'adminPassword': {'value': 'x'}, 'sessionSecret': {'existingSecret': 'session'}, 'settingsSync': {'enabled': True}, 'sharedStore': {'existingSecret': 'valkey-url'}}
        _, dep = deployment(multi)
        self.assertEqual(env(dep)['SETTINGS_SYNC_ENABLED']['value'], 'true')

        # One replica can import its generated session secret and retain the old PVC.
        docs, dep = deployment({'sharedStore': {'existingSecret': 'valkey-url'}, 'persistence': {'enabled': True, 'annotations': {'helm.sh/resource-policy': 'keep'}}})
        self.assertIn('REDIS_URL', env(dep))
        self.assertNotIn('SESSION_SECRET', env(dep))
        pvc = next(doc for doc in docs if doc['kind'] == 'PersistentVolumeClaim')
        self.assertEqual(pvc['metadata']['annotations'], {'helm.sh/resource-policy': 'keep'})
        self.assertEqual(pvc['spec']['resources']['requests']['storage'], '1Gi')

        for invalid in [
            {**multi, 'sharedStore': {}},                                      # settings sync without state
            {**multi, 'persistence': {'enabled': True}},                       # three pods on one RWO volume
            {**session, 'sharedStore': {'url': 'valkey:6379'}},                # not a redis URL
            {**session, 'sharedStore': {'url': 'redis://valkey:6379/0'}},      # no password
            {**session, 'sharedStore': {'url': 'redis://user@valkey:6379'}},   # user without password
            {'replicaCount': 2, 'adminPassword': {'value': 'x'}, 'sessionSecret': {'existingSecret': 'session'}},  # several replicas without a store
            {'replicaCount': 2, 'adminPassword': {'value': 'x'}, 'sessionSecret': {'existingSecret': 'session'}, 'persistence': {'enabled': True, 'accessMode': 'ReadWriteMany'}},  # RWX is no substitute
            {**multi, 'sessionSecret': {}},                                    # several replicas without a pinned secret
        ]:
            with self.subTest(values=invalid):
                render({'webmail': {'enabled': True, **invalid}}, succeeds=False)

    def test_webmail_autoscaling_and_anti_affinity(self):
        docs = render({'webmail': {'enabled': True}})
        self.assertFalse(any(doc['kind'] == 'HorizontalPodAutoscaler' for doc in docs))
        deployment = next(doc for doc in docs if doc['kind'] == 'Deployment')
        self.assertEqual(deployment['spec']['replicas'], 1)

        docs = render({'webmail': {'enabled': True, 'adminPassword': {'value': 'x'}, 'sessionSecret': {'existingSecret': 'webmail-session'}, 'sharedStore': {'existingSecret': 'valkey-url'}, 'podAntiAffinityPreset': 'soft', 'autoscaling': {'enabled': True, 'maxReplicas': 4}}})
        hpa = next(doc for doc in docs if doc['kind'] == 'HorizontalPodAutoscaler')
        self.assertEqual(hpa['metadata']['name'], 'stalwart-webmail')
        self.assertEqual(hpa['spec']['scaleTargetRef'], {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'name': 'stalwart-webmail'})
        self.assertEqual(hpa['spec']['maxReplicas'], 4)
        deployment = next(doc for doc in docs if doc['kind'] == 'Deployment')
        self.assertNotIn('replicas', deployment['spec'])
        env = {e['name']: e for e in deployment['spec']['template']['spec']['containers'][0]['env']}
        self.assertNotIn('ADMIN_CONFIG_READONLY', env)
        term = deployment['spec']['template']['spec']['affinity']['podAntiAffinity']['preferredDuringSchedulingIgnoredDuringExecution'][0]['podAffinityTerm']
        self.assertEqual(term['labelSelector']['matchLabels']['app.kubernetes.io/component'], 'webmail')

        for invalid in [
            {'webmail': {'autoscaling': {'enabled': True}}},
            {'webmail': {'enabled': True, 'autoscaling': {'enabled': True}}},  # max 5 needs pinned admin password
            {'webmail': {'enabled': True, 'adminPassword': {'value': 'x'}, 'autoscaling': {'enabled': True}, 'persistence': {'enabled': True}}},  # RWO + max 5
            {'webmail': {'enabled': True, 'adminPassword': {'value': 'x'}, 'sessionSecret': {'existingSecret': 'webmail-session'}, 'autoscaling': {'enabled': True, 'minReplicas': 5, 'maxReplicas': 2}}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_backend_selection(self):
        import json
        def config(docs):
            return json.loads(next(doc for doc in docs if doc['kind'] == 'ConfigMap')['data']['config.json'])
        self.assertEqual(config(render()), {'@type': 'RocksDb', 'path': '/var/lib/stalwart'})
        values = {'dataStore': {'backend': 'postgresql', 'postgresql': {'host': 'postgres.db', 'existingSecret': 'database', 'passwordSecretKey': 'password'}}, 'persistence': {'enabled': False}, 'replicaCount': 2, 'coordinator': {'externallyManaged': True}}
        docs = render(values)
        data = config(docs)
        self.assertEqual(data['@type'], 'PostgreSql')
        self.assertNotIn('path', data)
        self.assertTrue(data['useTls'])
        env = workload(docs)['spec']['template']['spec']['containers'][0]['env']
        self.assertEqual(env[0]['valueFrom']['secretKeyRef'], {'name': 'database', 'key': 'password'})
        values['config'] = {'@type': 'PostgreSql', 'host': 'custom'}
        self.assertEqual(config(render(values)), values['config'])
        for invalid in [
            {'dataStore': {'backend': 'unknown'}},
            {'dataStore': {'backend': 'postgresql'}},
            {'dataStore': {'backend': 'postgresql', 'postgresql': {'host': 'db'}}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_s3_provisioning(self):
        import json
        self.assertFalse(any(doc['kind'] == 'Job' for doc in render()))
        values = {'blobStore': {'backend': 's3', 's3': {'bucket': 'mail', 'existingSecret': 's3-credentials'}}, 'provisioning': {'existingSecret': 'admin-credentials'}}
        docs = render(values)
        planmap = next(doc for doc in docs if doc['kind'] == 'ConfigMap' and doc['metadata']['name'].endswith('-provisioning'))
        plan = json.loads(planmap['data']['plan.ndjson'].splitlines()[0])
        self.assertEqual(plan['@type'], 'update')
        self.assertEqual(plan['object'], 'BlobStore')
        self.assertEqual(plan['value']['region'], {'@type': 'EuCentral1'})
        self.assertEqual(plan['value']['secretKey'], {'@type': 'EnvironmentVariable', 'variableName': 'STALWART_S3_SECRET_KEY'})
        # Stalwart rejects an empty keyPrefix string (invalidPatch); no prefix must be null.
        self.assertIsNone(plan['value']['keyPrefix'])
        prefixed = {**values, 'blobStore': {'backend': 's3', 's3': {'bucket': 'mail', 'existingSecret': 's3-credentials', 'keyPrefix': 'mail/'}}}
        prefixed_map = next(doc for doc in render(prefixed) if doc['kind'] == 'ConfigMap' and doc['metadata']['name'].endswith('-provisioning'))
        self.assertEqual(json.loads(prefixed_map['data']['plan.ndjson'].splitlines()[0])['value']['keyPrefix'], 'mail/')
        job = next(doc for doc in docs if doc['kind'] == 'Job')
        self.assertEqual(job['metadata']['annotations']['helm.sh/hook'], 'post-install,post-upgrade')
        pod = job['spec']['template']
        self.assertFalse(pod['spec']['automountServiceAccountToken'])
        self.assertNotEqual(pod['metadata']['labels']['app.kubernetes.io/name'], workload(docs)['spec']['selector']['matchLabels']['app.kubernetes.io/name'])
        auth = next(env for env in pod['spec']['containers'][0]['env'] if env['name'] == 'STALWART_PASSWORD')
        self.assertEqual(auth['valueFrom']['secretKeyRef'], {'name': 'admin-credentials', 'key': 'password'})
        server = workload(docs)['spec']['template']['spec']['containers'][0]
        for name in ['STALWART_S3_ACCESS_KEY_ID', 'STALWART_S3_SECRET_KEY']:
            self.assertEqual(next(env for env in server['env'] if env['name'] == name)['valueFrom']['secretKeyRef']['name'], 's3-credentials')
        values['blobStore']['s3'].update({'custom': {'url': 'https://minio.example.org', 'region': 'us-east-1'}})
        planmap = next(doc for doc in render(values) if doc['kind'] == 'ConfigMap' and doc['metadata']['name'].endswith('-provisioning'))
        self.assertEqual(json.loads(planmap['data']['plan.ndjson'].splitlines()[0])['value']['region'], {'@type': 'Custom', 'url': 'https://minio.example.org', 'region': 'us-east-1'})
        for invalid in [
            {'blobStore': {'backend': 's3'}},
            {'blobStore': {'backend': 's3', 's3': {'bucket': 'mail', 'existingSecret': 's3'}}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_all_credentials_from_existing_secrets(self):
        docs = render({
            'recoveryAdmin': {'enabled': True, 'existingSecret': 'recovery', 'secretKey': 'credential'},
            'dataStore': {'backend': 'postgresql', 'postgresql': {'host': 'db', 'existingSecret': 'postgres', 'passwordSecretKey': 'db-password'}},
            'blobStore': {'backend': 's3', 's3': {'bucket': 'mail', 'existingSecret': 's3', 'accessKeyIdSecretKey': 'id', 'secretKeySecretKey': 'key'}},
            'provisioning': {'existingSecret': 'provisioning', 'passwordSecretKey': 'admin-password', 'image': {'pullSecrets': ['cli-registry']}},
            'image': {'pullSecrets': ['server-registry']},
            'extraEnvVars': [{'name': 'OTHER_PASSWORD', 'valueFrom': {'secretKeyRef': {'name': 'other', 'key': 'password'}}}],
        })
        self.assertFalse(any(doc['kind'] == 'Secret' for doc in docs))
        server = workload(docs)['spec']['template']['spec']
        env = {entry['name']: entry for entry in server['containers'][0]['env']}
        for name, secret, key in [
            ('STALWART_RECOVERY_ADMIN', 'recovery', 'credential'),
            ('STALWART_DB_PASSWORD', 'postgres', 'db-password'),
            ('STALWART_S3_ACCESS_KEY_ID', 's3', 'id'),
            ('STALWART_S3_SECRET_KEY', 's3', 'key'),
            ('OTHER_PASSWORD', 'other', 'password'),
        ]:
            self.assertEqual(env[name]['valueFrom']['secretKeyRef'], {'name': secret, 'key': key})
        self.assertEqual(server['imagePullSecrets'], [{'name': 'server-registry'}])
        job = next(doc for doc in docs if doc['kind'] == 'Job')['spec']['template']['spec']
        self.assertEqual(job['imagePullSecrets'], [{'name': 'cli-registry'}])
        password = next(entry for entry in job['containers'][0]['env'] if entry['name'] == 'STALWART_PASSWORD')
        self.assertEqual(password['valueFrom']['secretKeyRef'], {'name': 'provisioning', 'key': 'admin-password'})

    def test_default_s3_requires_configuration(self):
        render(succeeds=False, raw_defaults=True)
        docs = render({'dataStore': {'postgresql': {'host': 'db', 'existingSecret': 'postgres'}}, 'blobStore': {'s3': {'bucket': 'mail', 'existingSecret': 's3'}}, 'provisioning': {'existingSecret': 'admin'}}, raw_defaults=True)
        self.assertTrue(any(doc['kind'] == 'Job' for doc in docs))
        import json
        config = json.loads(next(doc for doc in docs if doc['kind'] == 'ConfigMap' and doc['metadata']['name'].endswith('-config'))['data']['config.json'])
        self.assertEqual(config['@type'], 'PostgreSql')
        self.assertNotIn('path', config)
        statefulset = workload(docs)
        self.assertNotIn('volumeClaimTemplates', statefulset['spec'])
        self.assertIn({'name': 'data', 'emptyDir': {}}, statefulset['spec']['template']['spec']['volumes'])

    def test_metrics_monitoring(self):
        import json
        docs = render()
        self.assertFalse(any(doc['kind'] in ['Job', 'ServiceMonitor'] for doc in docs))

        values = {'metrics': {'enabled': True}, 'provisioning': {'existingSecret': 'admin-credentials'}}
        docs = render(values)
        job = next(doc for doc in docs if doc['kind'] == 'Job')
        planmap = next(doc for doc in docs if doc['kind'] == 'ConfigMap' and doc['metadata']['name'].endswith('-provisioning'))
        lines = [json.loads(line) for line in planmap['data']['plan.ndjson'].strip().splitlines()]
        metrics_plan = next(line for line in lines if line['object'] == 'Metrics')
        self.assertEqual(metrics_plan, {'@type': 'update', 'object': 'Metrics', 'value': {'prometheus': {'@type': 'Enabled'}}})
        server = workload(docs)['spec']['template']['spec']['containers'][0]
        self.assertNotIn('STALWART_METRICS_PASSWORD', [env['name'] for env in server['env'] or []])
        self.assertIsNotNone(job)

        values = {'metrics': {'enabled': True, 'auth': {'username': 'prometheus', 'existingSecret': 'metrics-auth'}, 'serviceMonitor': {'enabled': True, 'interval': '15s'}}, 'provisioning': {'existingSecret': 'admin-credentials'}}
        docs = render(values)
        planmap = next(doc for doc in docs if doc['kind'] == 'ConfigMap' and doc['metadata']['name'].endswith('-provisioning'))
        lines = [json.loads(line) for line in planmap['data']['plan.ndjson'].strip().splitlines()]
        metrics_plan = next(line for line in lines if line['object'] == 'Metrics')
        self.assertEqual(metrics_plan['value']['prometheus']['authUsername'], 'prometheus')
        self.assertEqual(metrics_plan['value']['prometheus']['authSecret'], {'@type': 'EnvironmentVariable', 'variableName': 'STALWART_METRICS_PASSWORD'})
        server = workload(docs)['spec']['template']['spec']['containers'][0]
        env = next(entry for entry in server['env'] if entry['name'] == 'STALWART_METRICS_PASSWORD')
        self.assertEqual(env['valueFrom']['secretKeyRef'], {'name': 'metrics-auth', 'key': 'password'})
        monitor = next(doc for doc in docs if doc['kind'] == 'ServiceMonitor')
        self.assertEqual(monitor['metadata']['namespace'], 'mail')
        self.assertEqual(monitor['spec']['selector']['matchLabels']['app.kubernetes.io/component'], 'management')
        self.assertEqual(monitor['spec']['endpoints'][0]['port'], 'mgmt')
        self.assertEqual(monitor['spec']['endpoints'][0]['path'], '/metrics/prometheus')
        self.assertEqual(monitor['spec']['endpoints'][0]['interval'], '15s')
        self.assertEqual(monitor['spec']['endpoints'][0]['basicAuth']['password'], {'name': 'metrics-auth', 'key': 'password'})
        secret = next(doc for doc in docs if doc['kind'] == 'Secret' and doc['metadata']['name'].endswith('-metrics-auth'))
        self.assertEqual(secret['stringData'], {'username': 'prometheus'})
        management_service = next(doc for doc in docs if doc['kind'] == 'Service' and doc['metadata']['name'].endswith('-management'))
        self.assertEqual(management_service['metadata']['labels']['app.kubernetes.io/component'], 'management')

        for invalid in [
            {'metrics': {'serviceMonitor': {'enabled': True}}},
            {'metrics': {'enabled': True, 'auth': {'existingSecret': 'metrics-auth'}}, 'provisioning': {'existingSecret': 'admin'}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_encryption_provisioning(self):
        # Default: encryption.provision is false and nothing else in this test's
        # values triggers the Job (the render() helper defaults blobStore
        # to 'existing' for isolation), so no plan exists at all.
        docs = render({'provisioning': {'existingSecret': 'admin'}})
        self.assertFalse(any(line['object'] == 'Encryption' for line in plan_lines(docs)))

        docs = render({'provisioning': {'existingSecret': 'admin'}, 'encryption': {'provision': True}})
        line = next(line for line in plan_lines(docs) if line['object'] == 'Encryption')
        self.assertEqual(line, {'@type': 'update', 'object': 'Encryption', 'value': {'atRestEnable': True}})
        self.assertFalse(any(line['object'] == 'Email' for line in plan_lines(docs)))

        # encryption.provision alone is enough to trigger the Job even with
        # everything else disabled, but still needs admin credentials.
        docs = render({'dataStore': {'backend': 'rocksdb'}, 'blobStore': {'backend': 'existing'}, 'encryption': {'provision': True, 'atRestEnable': False}, 'provisioning': {'password': 'admin-secret'}}, raw_defaults=True)
        self.assertTrue(any(doc['kind'] == 'Job' for doc in docs))
        line = next(line for line in plan_lines(docs) if line['object'] == 'Encryption')
        self.assertEqual(line['value'], {'atRestEnable': False})

        render({'dataStore': {'backend': 'rocksdb'}, 'blobStore': {'backend': 'existing'}, 'encryption': {'provision': True}}, succeeds=False, raw_defaults=True)
        # The pre-1.0.2 settings are rejected rather than silently ignored.
        render({'email': {'provision': True, 'encryptAtRest': True}}, succeeds=False)

    def test_blob_encryption_and_compression(self):
        def env(docs):
            return {e['name']: e for e in workload(docs)['spec']['template']['spec']['containers'][0]['env'] or []}

        docs = render({'provisioning': {'existingSecret': 'admin'}, 'hostname': 'mail.example.org', 'domain': 'example.org'})
        self.assertFalse(any(line['object'] in ('SymmetricKey', 'Email', 'FileStorage') for line in plan_lines(docs)))
        self.assertNotIn('STALWART_BLOB_KEY', env(docs))

        # The key: its secret reaches Stalwart through the environment, never the plan. Email and
        # FileStorage refer to it by its creation id; false clears the setting.
        docs = render({'provisioning': {'existingSecret': 'admin'},
                       'encryption': {'blobKey': {'existingSecret': 'blob', 'cipher': 'chacha20Poly1305', 'fileStorage': False}}})
        lines = plan_lines(docs)
        self.assertEqual([line for line in lines if line['object'] == 'SymmetricKey'], [{
            '@type': 'upsert', 'object': 'SymmetricKey', 'matchOn': ['description'],
            'value': {'blob-key': {'description': 'Helm chart blob key', 'cipher': 'chacha20Poly1305',
                                   'key': {'@type': 'EnvironmentVariable', 'variableName': 'STALWART_BLOB_KEY'}}}}])
        self.assertEqual([line for line in lines if line['object'] in ('Email', 'FileStorage')], [
            {'@type': 'update', 'object': 'Email', 'value': {'blobEncryptionKey': '#blob-key'}},
            {'@type': 'update', 'object': 'FileStorage', 'value': {'blobEncryptionKey': None}}])
        # The reference must follow the key in the plan.
        objects = [line['object'] for line in lines]
        self.assertLess(objects.index('SymmetricKey'), objects.index('Email'))
        self.assertEqual(env(docs)['STALWART_BLOB_KEY']['valueFrom'], {'secretKeyRef': {'name': 'blob', 'key': 'key'}})
        self.assertNotIn('blobKey', json.loads(next(d for d in docs if d['kind'] == 'ConfigMap' and d['metadata']['name'] == 'stalwart-reconcile')['data']['config.json']))
        # With compression, one update per object carries both settings.
        docs = render({'provisioning': {'existingSecret': 'admin'}, 'blobStore': {'backend': 'existing', 'compression': 'lz4'},
                       'encryption': {'blobKey': {'existingSecret': 'blob'}}})
        self.assertEqual([line for line in plan_lines(docs) if line['object'] in ('Email', 'FileStorage')], [
            {'@type': 'update', 'object': 'Email', 'value': {'compressionAlgorithm': 'lz4', 'blobEncryptionKey': '#blob-key'}},
            {'@type': 'update', 'object': 'FileStorage', 'value': {'compressionAlgorithm': 'lz4', 'blobEncryptionKey': '#blob-key'}}])
        render({'encryption': {'blobKey': {'existingSecret': 'blob'}}}, succeeds=False)
        render({'provisioning': {'existingSecret': 'admin'}, 'encryption': {'blobKey': {'existingSecret': 'blob', 'cipher': 'aes128'}}}, succeeds=False)

        # Compression alone, applied to both blob kinds.
        docs = render({'provisioning': {'existingSecret': 'admin'}, 'blobStore': {'backend': 'existing', 'compression': 'zstd'}})
        self.assertEqual([line for line in plan_lines(docs) if line['object'] in ('Email', 'FileStorage')], [
            {'@type': 'update', 'object': 'Email', 'value': {'compressionAlgorithm': 'zstd'}},
            {'@type': 'update', 'object': 'FileStorage', 'value': {'compressionAlgorithm': 'zstd'}}])
        render({'provisioning': {'existingSecret': 'admin'}, 'blobStore': {'backend': 'existing', 'compression': 'brotli'}}, succeeds=False)

    def test_oidc_directory_provisioning(self):
        # Disabled by default: no Directory/Authentication lines even
        # when something else already triggers the provisioning Job.
        docs = render({'provisioning': {'existingSecret': 'admin'}})
        self.assertFalse(any(line['object'] in ('Directory', 'Authentication') for line in plan_lines(docs)))

        # oidc.enabled alone declares the Directory but never touches
        # Authentication -- inert until activate is also set.
        docs = render({'provisioning': {'existingSecret': 'admin'}, 'oidc': {'enabled': True, 'issuerUrl': 'https://keycloak.example.org/realms/mail'}})
        lines = plan_lines(docs)
        self.assertFalse(any(line['object'] == 'Authentication' for line in lines))
        directory_line = next(line for line in lines if line['object'] == 'Directory')
        self.assertEqual(directory_line['@type'], 'upsert')
        self.assertEqual(directory_line['matchOn'], ['description'])
        oidc_value = directory_line['value']['#keycloak']
        self.assertEqual(oidc_value['@type'], 'Oidc')
        self.assertEqual(oidc_value['issuerUrl'], 'https://keycloak.example.org/realms/mail')
        # Stalwart's own default for tokens without its scopes, and no extra audiences.
        self.assertEqual(oidc_value['unscopedTokens'], 'reject')
        self.assertEqual(oidc_value['acceptedAudiences'], {})
        self.assertNotIn('requireScopes', oidc_value)
        self.assertEqual(oidc_value['claimUsername'], 'preferred_username')

        # activate=true also cross-references the declared Directory from
        # the Authentication singleton, and custom name/claims flow through.
        docs = render({
            'provisioning': {'existingSecret': 'admin'},
            'oidc': {
                'enabled': True,
                'activate': True,
                'name': 'my-idp',
                'issuerUrl': 'https://keycloak.example.org/realms/mail',
                'usernameDomain': 'example.org',
                'claimGroups': 'groups',
                'acceptedAudiences': ['webmail', 'stalwart'],
                'unscopedTokens': 'interoperable',
            },
        })
        lines = plan_lines(docs)
        directory_line = next(line for line in lines if line['object'] == 'Directory')
        self.assertIn('#my-idp', directory_line['value'])
        self.assertEqual(directory_line['value']['#my-idp']['usernameDomain'], 'example.org')
        self.assertEqual(directory_line['value']['#my-idp']['claimGroups'], 'groups')
        # Set<T> encoding on the wire.
        self.assertEqual(directory_line['value']['#my-idp']['acceptedAudiences'], {'webmail': True, 'stalwart': True})
        self.assertEqual(directory_line['value']['#my-idp']['unscopedTokens'], 'interoperable')
        # The values of Stalwart 0.16 are gone, and unknown policies are refused.
        for invalid in [{'requireAudience': 'x'}, {'requireScopes': ['openid']}, {'unscopedTokens': 'all'}]:
            with self.subTest(values=invalid):
                render({'provisioning': {'existingSecret': 'admin'}, 'oidc': {'enabled': True, 'issuerUrl': 'https://kc.example.org/realms/x', **invalid}}, succeeds=False)
        auth_line = next(line for line in lines if line['object'] == 'Authentication')
        self.assertEqual(auth_line, {'@type': 'update', 'object': 'Authentication', 'value': {'directoryId': '#my-idp'}})

        for invalid in [
            {'oidc': {'activate': True}},
            {'oidc': {'enabled': True}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_webmail(self):
        # Disabled by default: none of the webmail resources render.
        docs = render()
        self.assertFalse(any(doc['kind'] == 'Deployment' for doc in docs))
        self.assertFalse(any('webmail' in doc['metadata']['name'] for doc in docs))

        # Minimal enable: jmapServerUrl auto-derives from the internal
        # http Service port, no persistence, no OAuth.
        docs = render({'webmail': {'enabled': True}})
        deployment = next(doc for doc in docs if doc['kind'] == 'Deployment')
        self.assertEqual(deployment['metadata']['name'], 'stalwart-webmail')
        self.assertEqual(deployment['spec']['selector']['matchLabels'], {'app.kubernetes.io/name': 'stalwart', 'app.kubernetes.io/instance': 'stalwart', 'app.kubernetes.io/component': 'webmail'})
        container = deployment['spec']['template']['spec']['containers'][0]
        env = {e['name']: e for e in container['env']}
        # A new server has no listener on port 80: fall back to the management Service.
        self.assertEqual(env['JMAP_SERVER_URL']['value'], 'http://stalwart-management:8080')
        self.assertNotIn('strategy', deployment['spec'])
        self.assertNotIn('SESSION_SECRET', env)
        self.assertNotIn('ADMIN_PASSWORD', env)
        self.assertNotIn('OAUTH_ENABLED', env)
        # Telemetry is left to Bulwark's admin page unless the values decide it.
        self.assertNotIn('BULWARK_TELEMETRY', env)
        docs = render({'webmail': {'enabled': True, 'telemetry': {'enabled': True}}})
        telemetry_env = {e['name']: e for e in next(doc for doc in docs if doc['kind'] == 'Deployment')['spec']['template']['spec']['containers'][0]['env']}
        self.assertEqual(telemetry_env['BULWARK_TELEMETRY']['value'], 'on')
        self.assertEqual(container['livenessProbe']['httpGet'], {'path': '/api/health/live', 'port': 'http'})
        self.assertEqual(container['readinessProbe']['httpGet'], {'path': '/api/ready', 'port': 'http'})
        volumes = {v['name']: v for v in deployment['spec']['template']['spec']['volumes']}
        self.assertEqual(volumes['data'], {'name': 'data', 'emptyDir': {}})
        self.assertFalse(any(doc['kind'] == 'PersistentVolumeClaim' and 'webmail' in doc['metadata']['name'] for doc in docs))
        self.assertFalse(any(doc['kind'] == 'Ingress' and 'webmail' in doc['metadata']['name'] for doc in docs))
        self.assertFalse(any(doc['kind'] == 'Secret' and doc['metadata']['name'].endswith('-webmail-env') for doc in docs))

        # Fuller config: explicit jmapServerUrl, persistence, ingress,
        # session/admin credentials (mixed existingSecret + plain
        # fallback), and OAuth wired to the top-level oidc.issuerUrl.
        docs = render({
            'webmail': {
                'enabled': True,
                'jmapServerUrl': 'https://mail.example.org',
                'persistence': {'enabled': True},
                'ingress': {'enabled': True, 'host': 'webmail.example.org'},
                'sessionSecret': {'value': 'dev-session'},
                'adminPassword': {'existingSecret': 'bulwark-admin', 'secretKey': 'password'},
                'telemetry': {'enabled': False},
                'oauth': {'enabled': True, 'clientId': 'bulwark', 'clientSecret': 'dev-client-secret'},
            },
            'oidc': {'enabled': True, 'issuerUrl': 'https://keycloak.example.org/realms/mail'},
            'provisioning': {'existingSecret': 'admin'},
        })
        deployment = next(doc for doc in docs if doc['kind'] == 'Deployment')
        container = deployment['spec']['template']['spec']['containers'][0]
        env = {e['name']: e for e in container['env']}
        self.assertEqual(env['JMAP_SERVER_URL']['value'], 'https://mail.example.org')
        self.assertEqual(env['BULWARK_TELEMETRY']['value'], 'off')
        self.assertEqual(env['SESSION_SECRET']['valueFrom']['secretKeyRef'], {'name': 'stalwart-webmail-env', 'key': 'sessionSecret'})
        self.assertEqual(env['ADMIN_PASSWORD']['valueFrom']['secretKeyRef'], {'name': 'bulwark-admin', 'key': 'password'})
        self.assertEqual(env['OAUTH_CLIENT_ID']['value'], 'bulwark')
        self.assertEqual(env['OAUTH_CLIENT_SECRET']['valueFrom']['secretKeyRef'], {'name': 'stalwart-webmail-env', 'key': 'oauthClientSecret'})
        self.assertEqual(env['OAUTH_ISSUER_URL']['value'], 'https://keycloak.example.org/realms/mail')
        secret = next(doc for doc in docs if doc['kind'] == 'Secret' and doc['metadata']['name'] == 'stalwart-webmail-env')
        self.assertEqual(secret['stringData'], {'sessionSecret': 'dev-session', 'oauthClientSecret': 'dev-client-secret'})

        # A public client (PKCE, no secret) references no Secret that would not exist.
        public = render({'webmail': {'enabled': True, 'oauth': {'enabled': True, 'clientId': 'bulwark'}}})
        public_env = {e['name']: e for e in next(doc for doc in public if doc['kind'] == 'Deployment')['spec']['template']['spec']['containers'][0]['env']}
        self.assertEqual(public_env['OAUTH_CLIENT_ID']['value'], 'bulwark')
        self.assertNotIn('OAUTH_CLIENT_SECRET', public_env)
        self.assertFalse(any(doc['kind'] == 'Secret' and doc['metadata']['name'] == 'stalwart-webmail-env' for doc in public))
        pvc =next(doc for doc in docs if doc['kind'] == 'PersistentVolumeClaim' and doc['metadata']['name'] == 'stalwart-webmail-data')
        self.assertEqual(pvc['spec']['resources']['requests']['storage'], '1Gi')
        ingress = next(doc for doc in docs if doc['kind'] == 'Ingress' and doc['metadata']['name'] == 'stalwart-webmail')
        self.assertEqual(ingress['spec']['rules'][0]['host'], 'webmail.example.org')
        self.assertEqual(ingress['spec']['rules'][0]['http']['paths'][0]['backend']['service']['name'], 'stalwart-webmail')

        # The JMAP fallback uses the management Service, so the mail Service is optional.
        self.assertTrue(any(doc['kind'] == 'Deployment' for doc in render({'webmail': {'enabled': True}, 'service': {'enabled': False}})))

        for invalid in [
            {'webmail': {'ingress': {'enabled': True}}},
            {'webmail': {'enabled': True, 'oauth': {'enabled': True}}},
            {'webmail': {'enabled': True, 'oauth': {'enabled': True, 'clientId': 'x', 'autoSso': True}}},
            {'webmail': {'enabled': True, 'replicaCount': 2, 'persistence': {'enabled': True}}},
            {'webmail': {'enabled': True, 'settingsSync': {'enabled': True}}},
            {'webmail': {'enabled': True, 'replicaCount': 2}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_webmail_multi_replica_session_secret(self):
        for scaling in [{'replicaCount': 2}, {'autoscaling': {'enabled': True, 'maxReplicas': 2}}]:
            for persistence in [{'enabled': False}, {'enabled': True, 'accessMode': 'ReadWriteMany'}]:
                base = {'enabled': True, 'adminPassword': {'value': 'fixed-pw'}, 'sharedStore': {'existingSecret': 'valkey-url'}, 'persistence': persistence, **scaling}
                with self.subTest(scaling=scaling, persistence=persistence):
                    error = render({'webmail': base}, succeeds=False)
                    self.assertIn('requires webmail.sessionSecret.existingSecret or .value', error)
                    error = render({'webmail': {**base, 'sessionSecret': {'value': 'x' * 31}}}, succeeds=False)
                    self.assertIn('at least 32 characters', error)
                    for secret in [{'value': 'x' * 32}, {'existingSecret': 'shared-session', 'secretKey': 'session-key', 'value': 'ignored'}]:
                        docs = render({'webmail': {**base, 'sessionSecret': secret}})
                        deployment = next(doc for doc in docs if doc['kind'] == 'Deployment')
                        env = {e['name']: e for e in deployment['spec']['template']['spec']['containers'][0]['env']}
                        ref = env['SESSION_SECRET']['valueFrom']['secretKeyRef']
                        if secret.get('existingSecret'):
                            self.assertEqual(ref, {'name': 'shared-session', 'key': 'session-key'})
                        else:
                            managed = next(doc for doc in docs if doc['kind'] == 'Secret' and doc['metadata']['name'] == ref['name'])
                            self.assertEqual(managed['stringData'][ref['key']], secret['value'])

    def test_webmail_multi_replica_without_volume(self):
        # Shared-store replicas need no volume and can still change admin config.
        docs = render({'webmail': {'enabled': True, 'replicaCount': 3, 'adminPassword': {'value': 'fixed-pw'}, 'sessionSecret': {'existingSecret': 'webmail-session'}, 'sharedStore': {'existingSecret': 'valkey-url'}}})
        deployment = next(doc for doc in docs if doc['kind'] == 'Deployment')
        self.assertEqual(deployment['spec']['replicas'], 3)
        env = {e['name']: e for e in deployment['spec']['template']['spec']['containers'][0]['env']}
        self.assertNotIn('ADMIN_CONFIG_READONLY', env)
        volumes = {v['name']: v for v in deployment['spec']['template']['spec']['volumes']}
        self.assertEqual(volumes['data'], {'name': 'data', 'emptyDir': {}})
        self.assertFalse(any(doc['kind'] == 'PersistentVolumeClaim' for doc in docs))

        # Explicit adminConfigReadonly is passed through as set.
        docs = render({'webmail': {'enabled': True, 'adminConfigReadonly': True}})
        deployment = next(doc for doc in docs if doc['kind'] == 'Deployment')
        env = {e['name']: e for e in deployment['spec']['template']['spec']['containers'][0]['env']}
        self.assertEqual(env['ADMIN_CONFIG_READONLY']['value'], 'true')

        # Shared RWX storage without a store is rejected: it cannot share sign-in limits or admin sessions.
        error = render({'webmail': {
            'enabled': True,
            'replicaCount': 3,
            'adminPassword': {'value': 'fixed-pw'},
            'sessionSecret': {'existingSecret': 'webmail-session'},
            'persistence': {'enabled': True, 'accessMode': 'ReadWriteMany'},
        }}, succeeds=False)
        self.assertIn('requires webmail.sharedStore', error)

    def test_credential_value_fallback(self):
        values = {
            'dataStore': {'backend': 'postgresql', 'postgresql': {'host': 'db', 'password': 'pg-secret'}},
            'blobStore': {'backend': 's3', 's3': {'bucket': 'mail', 'accessKeyId': 'AKIA', 'secretKey': 's3-secret'}},
            'provisioning': {'password': 'admin-secret'},
            'metrics': {'enabled': True, 'auth': {'username': 'prom', 'password': 'metrics-secret'}, 'serviceMonitor': {'enabled': True}},
        }
        docs = render(values, raw_defaults=True)
        managed = next(doc for doc in docs if doc['kind'] == 'Secret' and doc['metadata']['name'].endswith('-env'))
        self.assertEqual(managed['stringData'], {
            'postgresPassword': 'pg-secret',
            's3AccessKeyId': 'AKIA',
            's3SecretKey': 's3-secret',
            'provisioningPassword': 'admin-secret',
            'metricsPassword': 'metrics-secret',
        })
        server = workload(docs)['spec']['template']['spec']['containers'][0]
        env = {entry['name']: entry for entry in server['env']}
        for name, key in [
            ('STALWART_DB_PASSWORD', 'postgresPassword'),
            ('STALWART_S3_ACCESS_KEY_ID', 's3AccessKeyId'),
            ('STALWART_S3_SECRET_KEY', 's3SecretKey'),
            ('STALWART_METRICS_PASSWORD', 'metricsPassword'),
        ]:
            self.assertEqual(env[name]['valueFrom']['secretKeyRef'], {'name': 'stalwart-env', 'key': key})
        job = next(doc for doc in docs if doc['kind'] == 'Job')['spec']['template']['spec']
        password = next(entry for entry in job['containers'][0]['env'] if entry['name'] == 'STALWART_PASSWORD')
        self.assertEqual(password['valueFrom']['secretKeyRef'], {'name': 'stalwart-env', 'key': 'provisioningPassword'})
        monitor = next(doc for doc in docs if doc['kind'] == 'ServiceMonitor')
        self.assertEqual(monitor['metadata']['namespace'], 'mail')
        self.assertEqual(monitor['spec']['endpoints'][0]['basicAuth']['password'], {'name': 'stalwart-env', 'key': 'metricsPassword'})

        # existingSecret still takes priority over a plain value when both are set.
        values['dataStore']['postgresql']['existingSecret'] = 'postgres-external'
        docs = render(values, raw_defaults=True)
        server = workload(docs)['spec']['template']['spec']['containers'][0]
        env = {entry['name']: entry for entry in server['env']}
        self.assertEqual(env['STALWART_DB_PASSWORD']['valueFrom']['secretKeyRef']['name'], 'postgres-external')
        managed = next(doc for doc in docs if doc['kind'] == 'Secret' and doc['metadata']['name'].endswith('-env'))
        self.assertNotIn('postgresPassword', managed['stringData'])

        for invalid in [
            {'dataStore': {'backend': 'postgresql', 'postgresql': {'host': 'db'}}, 'blobStore': {'backend': 'existing'}},
            {'dataStore': {'backend': 'rocksdb'}, 'blobStore': {'backend': 's3', 's3': {'bucket': 'mail', 'accessKeyId': 'AKIA'}}},
            {'dataStore': {'backend': 'rocksdb'}, 'blobStore': {'backend': 'existing'}, 'metrics': {'enabled': True}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False, raw_defaults=True)

    def test_server_services_do_not_select_webmail(self):
        docs = render({'webmail': {'enabled': True, 'jmapServerUrl': 'https://mail.example.org', 'sessionSecret': {'existingSecret': 's'}, 'adminPassword': {'existingSecret': 'a'}}, 'podAntiAffinityPreset': 'soft'})
        server_pod = workload(docs)['spec']['template']
        webmail_pod = next(doc for doc in docs if doc['kind'] == 'Deployment')['spec']['template']
        def selects(selector, labels):
            return all(labels.get(key) == value for key, value in selector.items())
        for name in ['stalwart', 'stalwart-management', 'stalwart-headless']:
            selector = next(doc for doc in docs if doc['kind'] == 'Service' and doc['metadata']['name'] == name)['spec']['selector']
            self.assertTrue(selects(selector, server_pod['metadata']['labels']), name)
            self.assertFalse(selects(selector, webmail_pod['metadata']['labels']), name)
        self.assertTrue(selects(workload(docs)['spec']['selector']['matchLabels'], server_pod['metadata']['labels']))
        self.assertFalse(selects(workload(docs)['spec']['selector']['matchLabels'], webmail_pod['metadata']['labels']))
        term = server_pod['spec']['affinity']['podAntiAffinity']['preferredDuringSchedulingIgnoredDuringExecution'][0]
        self.assertEqual(term['podAffinityTerm']['labelSelector']['matchLabels']['app.kubernetes.io/component'], 'server')

    def test_extra_provisioning_plan(self):
        extra = [
            {'@type': 'upsert', 'object': 'Domain', 'matchOn': ['name'], 'value': {'main': {'name': 'example.org'}}},
            {'@type': 'update', 'object': 'SystemSettings', 'value': {'defaultHostname': 'mail.example.org', 'defaultDomainId': '#main'}},
        ]
        # extraPlan alone triggers the Job and is appended verbatim after
        # the chart's own lines, in order.
        docs = render({'provisioning': {'existingSecret': 'admin', 'extraPlan': extra}, 'oidc': {'enabled': True, 'issuerUrl': 'https://keycloak.example.org/realms/mail'}})
        self.assertTrue(any(doc['kind'] == 'Job' for doc in docs))
        lines = plan_lines(docs)
        self.assertEqual(lines[0]['object'], 'Directory')
        self.assertEqual(lines[-2:], extra)

        for invalid in [
            {'provisioning': {'extraPlan': extra}},
            {'provisioning': {'existingSecret': 'admin', 'extraPlan': [{'object': 'Domain'}]}},
            {'provisioning': {'existingSecret': 'admin', 'extraPlan': [{'@type': 'merge', 'object': 'Domain'}]}},
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_console_logging(self):
        # On by default: a console tracer, and the default file tracer switched off.
        lines = plan_lines(render({'provisioning': {'existingSecret': 'admin'}, 'logging': {'console': {'level': 'debug'}}}))
        tracers = {next(iter(line['value'])): next(iter(line['value'].values())) for line in lines if line['object'] == 'Tracer'}
        self.assertEqual(tracers['console']['@type'], 'Stdout')
        self.assertTrue(tracers['console']['enable'])
        self.assertEqual(tracers['console']['level'], 'debug')
        self.assertEqual(tracers['file']['@type'], 'Log')
        self.assertFalse(tracers['file']['enable'])
        self.assertTrue(all(line['matchOn'] == ['@type'] for line in lines if line['object'] == 'Tracer'))
        # Off: no tracer lines; alone it no longer triggers the Job.
        docs = render({'logging': {'console': {'enabled': False}}})
        self.assertFalse(any(line['object'] == 'Tracer' for line in plan_lines(docs)))
        self.assertFalse(any(doc['kind'] == 'Job' for doc in docs))
        render({'provisioning': {'existingSecret': 'admin'}, 'logging': {'console': {'level': 'verbose'}}}, succeeds=False)

    def test_certificate_reload_cronjob(self):
        # Disabled by default.
        docs = render({'provisioning': {'existingSecret': 'admin'}})
        self.assertFalse(any(doc['kind'] == 'CronJob' for doc in docs))

        docs = render({'provisioning': {'existingSecret': 'admin'}, 'certificateReload': {'enabled': True, 'schedule': '30 2 * * *', 'timeZone': 'Europe/Berlin'}})
        cronjob = next(doc for doc in docs if doc['kind'] == 'CronJob')
        self.assertEqual(cronjob['spec']['schedule'], '30 2 * * *')
        self.assertEqual(cronjob['spec']['timeZone'], 'Europe/Berlin')
        self.assertEqual(cronjob['spec']['concurrencyPolicy'], 'Forbid')
        pod = cronjob['spec']['jobTemplate']['spec']['template']['spec']
        self.assertFalse(pod['automountServiceAccountToken'])
        container = pod['containers'][0]
        env = {item['name']: item for item in container['env']}
        self.assertEqual(env['STALWART_URL']['value'], 'http://stalwart-management:8080')
        self.assertEqual(env['STALWART_PASSWORD']['valueFrom']['secretKeyRef'], {'name': 'admin', 'key': 'password'})
        self.assertTrue(container['securityContext']['readOnlyRootFilesystem'])
        planmap = next(doc for doc in docs if doc['kind'] == 'ConfigMap' and doc['metadata']['name'] == 'stalwart-certificate-reload')
        lines = [json.loads(line) for line in planmap['data']['plan.ndjson'].strip().splitlines()]
        self.assertEqual(lines, [{'@type': 'create', 'object': 'Action', 'value': {'reload-tls': {'@type': 'ReloadTlsCertificates'}}}])

        # On its own it still needs credentials, and a plain password lands in the managed Secret.
        render({'certificateReload': {'enabled': True}}, succeeds=False)
        docs = render({'certificateReload': {'enabled': True}, 'provisioning': {'password': 'secret'}})
        managed = next(doc for doc in docs if doc['kind'] == 'Secret' and doc['metadata']['name'].endswith('-env'))
        self.assertEqual(managed['stringData']['provisioningPassword'], 'secret')
        # Only the WebUI Job, which checks that no WebUI pin of an earlier release is left.
        self.assertEqual([doc['metadata']['name'] for doc in docs if doc['kind'] == 'Job'], ['stalwart-webui'])

    def test_http_routes_to_management(self):
        # The mail Service can drop its HTTP ports, or be disabled entirely.
        docs = render({
            'service': {'enabled': False},
            'ingress': {'enabled': True, 'backend': 'management', 'hosts': [{'host': 'mail.example.org', 'paths': [{'path': '/'}]}]},
            'gatewayAPI': {'httpRoute': {'enabled': True, 'backend': 'management', 'parentRefs': [{'name': 'web'}]}},
        })
        ingress = next(doc for doc in docs if doc['kind'] == 'Ingress')
        backend = ingress['spec']['rules'][0]['http']['paths'][0]['backend']['service']
        self.assertEqual(backend, {'name': 'stalwart-management', 'port': {'name': 'mgmt'}})
        route = next(doc for doc in docs if doc['kind'] == 'HTTPRoute')
        self.assertEqual(route['spec']['rules'][0]['backendRefs'], [{'name': 'stalwart-management', 'port': 8080}])

        render({'ingress': {'enabled': True, 'backend': 'other', 'hosts': [{'host': 'mail.example.org', 'paths': [{'path': '/'}]}]}}, succeeds=False)

    def test_invalid_combinations(self):
        for values in [{'replicaCount': 2}, {'ingress': {'enabled': True}, 'service': {'enabled': False}}, {'livenessProbe': {'periodSeconds': 0}}, {'startupProbe': {'successThreshold': 2}}, {'recoveryAdmin': {'enabled': True}}]:
            with self.subTest(values=values):
                render(values, succeeds=False)


    def test_reconcile_restart(self):
        def reconcile(docs):
            return {(d['kind'], d['metadata']['namespace'], d['metadata']['name']): d for d in docs if d['metadata']['name'] == 'stalwart-reconcile'}

        def settings_hash(docs):
            configmap = next(d for d in docs if d['kind'] == 'ConfigMap' and d['metadata']['name'] == 'stalwart-reconcile')
            return json.loads(configmap['data']['config.json'])['restart']['settingsHash']

        # Nothing provisioned, nothing to restart: no Job and no RBAC.
        self.assertEqual(reconcile(render()), {})

        base = {'provisioning': {'existingSecret': 'admin'}, 'hostname': 'mail.example.org', 'domain': 'example.org'}
        docs = render(base)
        by = reconcile(docs)
        # The only permission without system accounts: restarting this release's StatefulSet.
        self.assertEqual(by[('Role', 'mail', 'stalwart-reconcile')]['rules'], [
            {'apiGroups': ['apps'], 'resources': ['statefulsets'], 'resourceNames': ['stalwart'], 'verbs': ['get', 'patch']},
        ])
        self.assertEqual(by[('RoleBinding', 'mail', 'stalwart-reconcile')]['subjects'],
                         [{'kind': 'ServiceAccount', 'name': 'stalwart-reconcile', 'namespace': 'mail'}])
        # After the provisioning Job, with a projected token instead of automounting.
        job = by[('Job', 'mail', 'stalwart-reconcile')]
        annotations = job['metadata']['annotations']
        self.assertEqual((annotations['helm.sh/hook'], annotations['helm.sh/hook-weight']), ('post-install,post-upgrade', '10'))
        self.assertEqual((annotations['argocd.argoproj.io/hook'], annotations['argocd.argoproj.io/sync-wave']), ('PostSync', '10'))
        pod = job['spec']['template']['spec']
        self.assertFalse(pod['automountServiceAccountToken'])
        token = next(v for v in pod['volumes'] if v['name'] == 'kube-api-access')['projected']['sources'][0]['serviceAccountToken']
        self.assertEqual(token['expirationSeconds'], 600)
        self.assertIn('@sha256:', pod['containers'][0]['image'])
        configmap = by[('ConfigMap', 'mail', 'stalwart-reconcile')]
        self.assertEqual(configmap['data']['reconcile.py'].strip(), (ROOT / 'files' / 'reconcile.py').read_text().strip())
        restart = json.loads(configmap['data']['config.json'])['restart']
        self.assertEqual((restart['namespace'], restart['statefulset'], restart['timeoutSeconds']), ('mail', 'stalwart', 600))
        # The StatefulSet itself does not carry the hash: Helm leaves the Job's annotation alone.
        self.assertNotIn('stalwart.s7n.systems/settings', workload(docs)['spec']['template']['metadata'].get('annotations', {}))

        # The hash follows the settings plan, extraPlan included, but not the system accounts.
        first = settings_hash(docs)
        self.assertEqual(settings_hash(render(base)), first)
        self.assertNotEqual(settings_hash(render({**base, 'hostname': 'mx.example.org'})), first)
        extra = {'@type': 'update', 'object': 'Http', 'value': {'clientIpSource': 'xForwardedFor'}}
        self.assertNotEqual(settings_hash(render({**base, 'provisioning': {**base['provisioning'], 'extraPlan': [extra]}})), first)
        account = {'id': 'mailer', 'name': 'mailer', 'secret': {'name': 'mailer-smtp'}}
        self.assertEqual(settings_hash(render({**base, 'systemAccounts': {'accounts': [account]}})), first)

    def test_system_accounts(self):
        admin = {'provisioning': {'existingSecret': 'admin'}, 'domain': 'example.org'}
        account = {
            'id': 'mailer', 'name': 'mailer', 'aliases': ['no-reply'],
            'appPassword': {'allowedIps': ['10.0.0.0/8'], 'permissions': ['authenticate', 'emailSend']},
            'secret': {'name': 'mailer-smtp', 'namespace': 'apps', 'keys': ['password', 'OTHER_KEY']},
        }
        docs = render({**admin, 'systemAccounts': {'accounts': [account]}})
        by = {(d['kind'], d['metadata'].get('namespace'), d['metadata']['name']): d for d in docs}

        # The Secret is declared without data: the Job is its only writer. Not kept on uninstall,
        # so another release can take its name over afterwards.
        secret = by[('Secret', 'apps', 'mailer-smtp')]
        self.assertNotIn('data', secret)
        self.assertNotIn('stringData', secret)
        self.assertNotIn('helm.sh/resource-policy', secret['metadata'].get('annotations') or {})

        # RBAC: the named Secret in its namespace; the StatefulSet in the release namespace.
        self.assertEqual(by[('Role', 'apps', 'stalwart-reconcile')]['rules'], [
            {'apiGroups': [''], 'resources': ['secrets'], 'resourceNames': ['mailer-smtp'], 'verbs': ['get', 'update']},
        ])
        self.assertEqual(by[('RoleBinding', 'apps', 'stalwart-reconcile')]['subjects'],
                         [{'kind': 'ServiceAccount', 'name': 'stalwart-reconcile', 'namespace': 'mail'}])
        for doc in docs:
            if doc['kind'] == 'Role':
                for rule in doc['rules']:
                    self.assertTrue(rule.get('resourceNames'), rule)

        config = json.loads(by[('ConfigMap', 'mail', 'stalwart-reconcile')]['data']['config.json'])
        self.assertEqual(config['stalwartUrl'], 'http://stalwart-management:8080')
        self.assertIsNone(config['smtpCheck'])
        entry = config['accounts'][0]
        self.assertEqual(entry['address'], 'mailer@example.org')
        self.assertEqual(entry['appPassword']['permissions'], {'@type': 'Replace', 'permissions': {'authenticate': True, 'emailSend': True}})
        self.assertEqual(entry['secret'], {'create': True, 'name': 'mailer-smtp', 'namespace': 'apps', 'keys': ['password', 'OTHER_KEY']})

        # The provisioning plan creates the domain and the account, without credentials.
        lines = plan_lines(docs)
        self.assertIn({'@type': 'upsert', 'object': 'Domain', 'matchOn': ['name'], 'value': {'system-domain-0': {'name': 'example.org'}}}, lines)
        self.assertEqual(next(line for line in lines if line['object'] == 'Account')['value']['system-mailer'], {
            '@type': 'User', 'name': 'mailer', 'domainId': '#system-domain-0', 'description': 'managed:stalwart/mailer',
            'aliases': {'0': {'name': 'no-reply', 'domainId': '#system-domain-0', 'enable': True}},
            'permissions': {'@type': 'Replace', 'enabledPermissions': {'authenticate': True, 'emailSend': True}},
        })

        # Defaults: the release namespace, the key "password", send-only permissions, inherited
        # app password permissions; an existing Secret is not declared.
        docs = render({**admin, 'systemAccounts': {'accounts': [{'id': 'bot', 'name': 'bot', 'secret': {'name': 'bot-smtp', 'create': False}}]}})
        entry = json.loads(next(d for d in docs if d['kind'] == 'ConfigMap' and d['metadata']['name'] == 'stalwart-reconcile')['data']['config.json'])['accounts'][0]
        self.assertEqual(entry['secret'], {'create': False, 'name': 'bot-smtp', 'namespace': 'mail', 'keys': ['password']})
        self.assertEqual(entry['permissions'], ['authenticate', 'emailSend'])
        self.assertEqual(entry['appPassword']['permissions'], {'@type': 'Inherit'})
        self.assertFalse(any(d['kind'] == 'Secret' and d['metadata']['name'] == 'bot-smtp' for d in docs))

        # An explicit empty list grants no permissions; only an omitted one gets the default.
        docs = render({**admin, 'systemAccounts': {'accounts': [{'id': 'off', 'name': 'off', 'permissions': [], 'secret': {'name': 'off-smtp'}}]}})
        account_line = next(line for line in plan_lines(docs) if line['object'] == 'Account')
        self.assertEqual(account_line['value']['system-off']['permissions'], {'@type': 'Replace', 'enabledPermissions': {}})

        # The reconcile Job restarts by rolling the StatefulSet: strategies that never complete
        # that rollout are refused while settings are provisioned, and accepted otherwise.
        provisioned = {**admin, 'hostname': 'mail.example.org'}
        render({**provisioned, 'updateStrategy': {'type': 'OnDelete'}}, succeeds=False)
        render({**provisioned, 'updateStrategy': {'type': 'RollingUpdate', 'rollingUpdate': {'partition': 1}}}, succeeds=False)
        render({**provisioned, 'updateStrategy': {'type': 'RollingUpdate', 'rollingUpdate': {'partition': 0}}})
        # Nothing provisioned and the WebUI not pinned: no Job waits for a rollout.
        render({**admin, 'updateStrategy': {'type': 'OnDelete'}})

        def accounts(*items, **extra):
            return {**admin, 'systemAccounts': {'accounts': list(items), **extra}}
        for invalid in [
            accounts(account, {**account, 'name': 'other', 'secret': {'name': 'x'}}),       # id twice
            accounts(account, {**account, 'id': 'other', 'secret': {'name': 'x'}}),         # account name twice
            accounts(account, {**account, 'id': 'b', 'name': 'b'}),                         # Secret twice
            accounts({**account, 'secret': {'name': 's', 'keys': []}}),                     # no key
            accounts({**account, 'secret': {'name': 's', 'data': {'password': 'x'}}}),      # removed setting
            accounts({**account, 'adoption': {'mode': 'chart'}}),                           # removed setting
            accounts({**account, 'id': 'Not_Valid'}),
            accounts({**account, 'appPassword': {'permissions': []}}),                      # empty: say it or omit it
            accounts({'id': 'x', 'name': 'x'}),                                             # no Secret
            accounts(account, smtpCheck={'enabled': True}),                                 # no host
            {'provisioning': {'existingSecret': 'admin'}, 'systemAccounts': {'accounts': [account]}},  # no domain
            {'domain': 'example.org', 'systemAccounts': {'accounts': [account]}},           # no admin credential
        ]:
            with self.subTest(values=invalid):
                render(invalid, succeeds=False)

    def test_host_aliases_init_containers_and_strict_values(self):
        pod = workload(render())['spec']['template']['spec']
        self.assertNotIn('hostAliases', pod)
        self.assertNotIn('initContainers', pod)
        aliases = [{'ip': '10.0.0.1', 'hostnames': ['id.example.org']}]
        init = [{'name': 'wait', 'image': 'busybox'}]
        pod = workload(render({'hostAliases': aliases, 'extraInitContainers': init}))['spec']['template']['spec']
        self.assertEqual((pod['hostAliases'], pod['initContainers']), (aliases, init))
        # Unknown top-level keys, e.g. typos, are rejected.
        render({'nodeSelecter': {'zone': 'a'}}, succeeds=False)

    def test_webmail_user_and_init_containers(self):
        docs = render({'webmail': {'enabled': True}})
        pod = next(d for d in docs if d['kind'] == 'Deployment')['spec']['template']['spec']
        self.assertNotIn('initContainers', pod)
        # The published image's user is nextjs (UID 1001).
        self.assertEqual((pod['securityContext']['runAsUser'], pod['securityContext']['runAsGroup'], pod['securityContext']['fsGroup']), (1001, 1001, 1001))
        init = [{'name': 'seed', 'image': 'busybox'}]
        docs = render({'webmail': {'enabled': True, 'extraInitContainers': init}})
        pod = next(d for d in docs if d['kind'] == 'Deployment')['spec']['template']['spec']
        self.assertEqual(pod['initContainers'], init)

    def test_webmail_existing_claim(self):
        docs = render({'webmail': {'enabled': True, 'persistence': {'enabled': True, 'existingClaim': 'restored-webmail'}}})
        self.assertFalse([d for d in docs if d['kind'] == 'PersistentVolumeClaim'])
        dep = next(d for d in docs if d['kind'] == 'Deployment')
        data = next(v for v in dep['spec']['template']['spec']['volumes'] if v['name'] == 'data')
        self.assertEqual(data, {'name': 'data', 'persistentVolumeClaim': {'claimName': 'restored-webmail'}})
        self.assertEqual(dep['spec']['strategy'], {'type': 'Recreate'})
        # Without persistence the claim is ignored.
        docs = render({'webmail': {'enabled': True, 'persistence': {'existingClaim': 'restored-webmail'}}})
        dep = next(d for d in docs if d['kind'] == 'Deployment')
        self.assertIn('emptyDir', next(v for v in dep['spec']['template']['spec']['volumes'] if v['name'] == 'data'))

    def test_webmail_logging_proxy_and_logout(self):
        def env(webmail):
            docs = render({'webmail': {'enabled': True, **webmail}})
            entries = next(d for d in docs if d['kind'] == 'Deployment')['spec']['template']['spec']['containers'][0]['env']
            names = [e['name'] for e in entries]
            self.assertEqual(len(names), len(set(names)))
            return {e['name']: e.get('value') for e in entries}
        values = env({})
        self.assertEqual((values['TRUSTED_PROXY_DEPTH'], values['LOG_FORMAT'], values['LOG_LEVEL']), ('1', 'text', 'info'))
        self.assertNotIn('OAUTH_END_SESSION', values)
        values = env({'trustedProxyDepth': 2, 'logFormat': 'json', 'oauth': {'enabled': True, 'clientId': 'bulwark', 'issuerUrl': 'https://id.example.org'}})
        self.assertEqual((values['TRUSTED_PROXY_DEPTH'], values['LOG_FORMAT'], values['OAUTH_END_SESSION']), ('2', 'json', 'true'))
        self.assertNotIn('OAUTH_END_SESSION_URL', values)
        self.assertNotIn('OAUTH_POST_LOGOUT_REDIRECT_URI', values)
        values = env({'oauth': {'enabled': True, 'clientId': 'bulwark', 'issuerUrl': 'https://id.example.org', 'endSession': False,
                                'endSessionUrl': 'https://id.example.org/logout', 'postLogoutRedirectUri': 'https://webmail.example.org/en/login'}})
        self.assertEqual((values['OAUTH_END_SESSION'], values['OAUTH_END_SESSION_URL'], values['OAUTH_POST_LOGOUT_REDIRECT_URI']),
                         ('false', 'https://id.example.org/logout', 'https://webmail.example.org/en/login'))
        self.assertNotIn('OAUTH_PASSWORD_FALLBACK_ENABLED', values)
        values = env({'oauth': {'enabled': True, 'clientId': 'bulwark', 'issuerUrl': 'https://id.example.org', 'only': True, 'passwordFallback': True}})
        self.assertEqual(values['OAUTH_PASSWORD_FALLBACK_ENABLED'], 'true')
        render({'webmail': {'enabled': True, 'oauth': {'enabled': True, 'clientId': 'bulwark', 'issuerUrl': 'https://id.example.org', 'passwordFallback': True}}}, succeeds=False)
        # extraEnv and extraEnvVars replace generated variables instead of duplicating them.
        values = env({'extraEnv': {'LOG_LEVEL': 'debug'}, 'extraEnvVars': [{'name': 'LOG_FORMAT', 'value': 'json'}]})
        self.assertEqual((values['LOG_LEVEL'], values['LOG_FORMAT']), ('debug', 'json'))
        for invalid in ({'logFormat': 'xml'}, {'logLevel': 'trace'}, {'trustedProxyDepth': 0},
                        {'oauth': {'endSessionUrl': 'http://id.example.org/logout'}},
                        {'extraEnvVars': [{'name': 'DUP', 'value': '1'}, {'name': 'DUP', 'value': '2'}]}):
            render({'webmail': {'enabled': True, **invalid}}, succeeds=False)

    def test_admin_account(self):
        client = {'id': 'connector', 'secret': {'name': 'connector-stalwart', 'namespace': 'apps'}}
        docs = render({'adminAccount': {'enabled': True, 'clients': [client]}, 'oidc': {'enabled': True, 'issuerUrl': 'https://id.example.org/realms/x'},
                       'domain': 'example.org', 'certificateReload': {'enabled': True}})
        by = {(d['kind'], d['metadata'].get('namespace'), d['metadata']['name']): d for d in docs}

        # No static administrator: no provisioning credentials needed, no chart-managed env Secret.
        self.assertNotIn(('Secret', 'mail', 'stalwart-env'), by)
        pod = workload(docs)['spec']['template']['spec']
        stalwart, gateway = pod['containers']
        recovery = next(e for e in stalwart['env'] if e['name'] == 'STALWART_RECOVERY_ADMIN')
        self.assertEqual(recovery['valueFrom'], {'secretKeyRef': {'name': 'stalwart-admin-account', 'key': 'STALWART_RECOVERY_ADMIN', 'optional': True}})

        # The gateway forwards its own port to the management listener on 127.0.0.1.
        self.assertEqual(gateway['name'], 'admin-gateway')
        self.assertEqual(gateway['command'], ['python3', '-I', '/gateway/gateway.py'])
        self.assertEqual({e['name']: e['value'] for e in gateway['env']}, {'GATEWAY_PORT': '8081', 'TARGET_PORT': '8080', 'PYTHONDONTWRITEBYTECODE': '1'})
        self.assertEqual(gateway['ports'], [{'name': 'admin', 'containerPort': 8081}])
        self.assertTrue(gateway['securityContext']['readOnlyRootFilesystem'])
        self.assertTrue(gateway['securityContext']['runAsNonRoot'])
        self.assertEqual(by[('ConfigMap', 'mail', 'stalwart-admin-gateway')]['data']['gateway.py'], (ROOT / 'files/gateway.py').read_text())
        self.assertIn('checksum/admin-gateway', workload(docs)['spec']['template']['metadata']['annotations'])
        service = by[('Service', 'mail', 'stalwart-admin')]['spec']
        self.assertEqual((service['type'], service['ports']), ('ClusterIP', [{'name': 'admin', 'port': 8081, 'targetPort': 'admin'}]))
        # Only its own Service routes to the gateway port.
        for doc in docs:
            if doc['kind'] in ('Service', 'Ingress', 'HTTPRoute') and doc['metadata']['name'] != 'stalwart-admin':
                self.assertNotIn("'admin'", str(doc.get('spec')).replace("'admin-", ''), doc['metadata']['name'])

        # The Secret is declared without data; the bootstrap Job is its only writer.
        secret = by[('Secret', 'mail', 'stalwart-admin-account')]
        self.assertNotIn('data', secret)
        self.assertNotIn('stringData', secret)
        self.assertNotIn('data', by[('Secret', 'apps', 'connector-stalwart')])
        self.assertEqual(by[('Role', 'mail', 'stalwart-reconcile')]['rules'][1]['resourceNames'], ['stalwart-admin-account'])
        self.assertEqual(by[('Role', 'apps', 'stalwart-reconcile')]['rules'], [
            {'apiGroups': [''], 'resources': ['secrets'], 'resourceNames': ['connector-stalwart'], 'verbs': ['get', 'update']}])

        # The bootstrap runs first, then every Job logs in with the account through the gateway.
        bootstrap = by[('Job', 'mail', 'stalwart-admin-bootstrap')]
        self.assertEqual(bootstrap['metadata']['annotations']['helm.sh/hook-weight'], '-10')
        self.assertEqual(bootstrap['metadata']['annotations']['argocd.argoproj.io/sync-wave'], '-10')
        container = bootstrap['spec']['template']['spec']['containers'][0]
        self.assertEqual(container['command'], ['python3', '-I', '/config/reconcile.py', 'bootstrap'])
        self.assertFalse([e for e in container['env'] if e['name'].startswith('STALWART_')])
        self.assertEqual(bootstrap['spec']['template']['spec']['serviceAccountName'], 'stalwart-reconcile')
        expected = [{'name': 'STALWART_USER', 'value': 'chart-admin@stalwart.internal'},
                    {'name': 'STALWART_PASSWORD', 'valueFrom': {'secretKeyRef': {'name': 'stalwart-admin-account', 'key': 'password'}}}]
        for job in (by[('Job', 'mail', 'stalwart-provisioning')], by[('Job', 'mail', 'stalwart-reconcile')],
                    by[('CronJob', 'mail', 'stalwart-certificate-reload')]['spec']['jobTemplate']):
            env = job['spec']['template']['spec']['containers'][0]['env']
            self.assertEqual([e for e in env if e['name'] in ('STALWART_USER', 'STALWART_PASSWORD')], expected)
            url = next((e['value'] for e in env if e['name'] == 'STALWART_URL'), None)
            self.assertIn(url, (None, 'http://stalwart-admin:8081'))

        config = json.loads(by[('ConfigMap', 'mail', 'stalwart-reconcile')]['data']['config.json'])
        self.assertEqual(config['stalwartUrl'], 'http://stalwart-admin:8081')
        self.assertEqual(config['adminAccount'], {
            'name': 'chart-admin', 'domain': 'stalwart.internal', 'address': 'chart-admin@stalwart.internal',
            'allowedIps': ['127.0.0.1', '::1'], 'secret': {'name': 'stalwart-admin-account', 'namespace': 'mail'},
            'clients': [{'id': 'admin-connector', 'name': 'chart-admin', 'address': 'chart-admin@stalwart.internal',
                         'appPassword': {'allowedIps': ['127.0.0.1', '::1'], 'permissions': {'@type': 'Inherit'}},
                         'secret': {'create': True, 'name': 'connector-stalwart', 'namespace': 'apps', 'keys': ['password']}}]})

        # The account alone still needs the reconcile RBAC for its bootstrap.
        docs = render({'adminAccount': {'enabled': True}})
        self.assertTrue(any(d['kind'] == 'Job' and d['metadata']['name'] == 'stalwart-admin-bootstrap' for d in docs))
        # Without it, nothing changes.
        docs = render({'provisioning': {'existingSecret': 'admin'}, 'hostname': 'mail.example.org', 'domain': 'example.org'})
        self.assertFalse([d for d in docs if 'admin-' in d['metadata']['name'] or d['metadata']['name'] == 'stalwart-admin'])
        self.assertEqual(len(workload(docs)['spec']['template']['spec']['containers']), 1)

    def test_admin_account_validation(self):
        enabled = {'enabled': True}
        cases = [
            ({'adminAccount': enabled, 'recoveryAdmin': {'enabled': True, 'password': 'x'}}, 'exclusive'),
            ({'adminAccount': {**enabled, 'domain': 'example.org'}, 'domain': 'example.org'}, 'must not be a mail domain'),
            ({'adminAccount': {**enabled, 'domain': 'example.org'}, 'mailDomain': 'example.org'}, 'must not be a mail domain'),
            ({'adminAccount': {**enabled, 'gateway': {'port': 8080}}}, 'must differ from the management port'),
            ({'adminAccount': {'clients': [{'id': 'a', 'secret': {'name': 's'}}]}}, 'requires adminAccount.enabled'),
            ({'adminAccount': {**enabled, 'clients': [{'id': 'a', 'secret': {'name': 's'}}, {'id': 'a', 'secret': {'name': 't'}}]}}, 'used twice'),
            ({'adminAccount': {**enabled, 'clients': [{'id': 'a', 'secret': {'name': 'stalwart-admin-account'}}]}}, 'used by another account'),
            ({'adminAccount': {**enabled, 'clients': [{'id': 'a', 'secret': {'name': 's'}}]},
              'systemAccounts': {'accounts': [{'id': 'm', 'name': 'm', 'secret': {'name': 's'}}]}, 'domain': 'example.org'}, 'used by another account'),
            ({'adminAccount': {**enabled, 'name': 'mailer'}, 'domain': 'example.org',
              'systemAccounts': {'accounts': [{'id': 'm', 'name': 'mailer', 'secret': {'name': 's'}}]}}, 'also a system account'),
            ({'adminAccount': {**enabled, 'autoscaling': True}}, 'adminAccount'),
        ]
        for values, message in cases:
            with self.subTest(message=message, values=values):
                self.assertIn(message, render(values, succeeds=False))
        # Autoscaling counts the gateway's requests.
        multi = {'dataStore': {'backend': 'postgresql', 'postgresql': {'host': 'pg', 'existingSecret': 'pg'}},
                 'coordinator': {'externallyManaged': True}, 'autoscaling': {'enabled': True, 'maxReplicas': 3, 'targetCPUUtilizationPercentage': 70}}
        error = render({**multi, 'adminAccount': {'enabled': True, 'gateway': {'resources': {'requests': None}}}}, succeeds=False)
        self.assertIn('sidecars admin-gateway', error)
        render({**multi, 'adminAccount': {'enabled': True}})

    def test_admin_account_network_policy(self):
        connector = {'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'apps'}}}
        ingress_nginx = {'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'ingress-nginx'}}}
        docs = render({'networkPolicy': {'enabled': True, 'management': {'from': [ingress_nginx]}}, 'ingress': {'enabled': True, 'backend': 'management', 'hosts': [{'host': 'mail.example.org', 'paths': [{'path': '/', 'pathType': 'Prefix'}]}]},
                       'adminAccount': {'enabled': True, 'gateway': {'from': [connector]}}, 'webmail': {'enabled': True}})
        server = next(d for d in docs if d['kind'] == 'NetworkPolicy' and d['metadata']['name'] == 'stalwart')['spec']
        rule = next(i for i in server['ingress'] if i['ports'] == [{'port': 'admin', 'protocol': 'TCP'}])
        jobs, extra = rule['from']
        self.assertEqual(extra, connector)
        self.assertEqual(jobs['podSelector']['matchLabels'], {'app.kubernetes.io/instance': 'stalwart'})
        allowed = jobs['podSelector']['matchExpressions'][0]['values']
        # Every pod that logs in with the account is admitted; the webmail and the ingress are not.
        for doc in docs:
            if doc['kind'] in ('Job', 'Deployment', 'StatefulSet', 'CronJob'):
                template = doc['spec']['jobTemplate']['spec']['template'] if doc['kind'] == 'CronJob' else doc['spec']['template']
                component = template['metadata']['labels'].get('app.kubernetes.io/component')
                env = [e['name'] for c in template['spec']['containers'] for e in c.get('env', [])]
                uses = 'STALWART_PASSWORD' in env or doc['metadata']['name'].endswith('admin-bootstrap')
                self.assertEqual(component in allowed, uses, doc['metadata']['name'])
        self.assertNotIn(ingress_nginx, rule['from'])

    def test_network_policies(self):
        self.assertFalse([d for d in render({'webmail': {'enabled': True}}) if d['kind'] == 'NetworkPolicy'])
        ingress_nginx = {'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'ingress-nginx'}}}
        relay = {'ipBlock': {'cidr': '192.0.2.0/24'}}
        extra = {'ports': [{'port': 9999}], 'from': [relay]}
        docs = render({'networkPolicy': {'enabled': True, 'management': {'from': [ingress_nginx]}, 'webmail': {'from': [ingress_nginx]},
                                         'extraIngress': [extra]},
                       'webmail': {'enabled': True}})
        policies = {d['metadata']['name']: d['spec'] for d in docs if d['kind'] == 'NetworkPolicy'}
        server, webmail = policies['stalwart'], policies['stalwart-webmail']
        self.assertEqual(server['podSelector']['matchLabels']['app.kubernetes.io/component'], 'server')
        self.assertEqual(server['policyTypes'], ['Ingress'])
        mail, management, appended = server['ingress']
        # Mail ports are open to any source by default.
        self.assertEqual(sorted(p['port'] for p in mail['ports']), ['https', 'imaps', 'smtp', 'smtps'])
        self.assertNotIn('from', mail)
        self.assertEqual(management['ports'], [{'port': 'mgmt', 'protocol': 'TCP'}])
        self.assertEqual(management['from'], [{'podSelector': {'matchLabels': {'app.kubernetes.io/instance': 'stalwart'}}}, ingress_nginx])
        self.assertEqual(appended, extra)
        self.assertEqual(webmail['podSelector']['matchLabels']['app.kubernetes.io/component'], 'webmail')
        # Restricted sources also admit the `helm test` pod.
        test_pod = {'podSelector': {'matchLabels': {'app.kubernetes.io/instance': 'stalwart', 'app.kubernetes.io/component': 'test'}}}
        self.assertEqual(webmail['ingress'], [{'ports': [{'port': 'http', 'protocol': 'TCP'}], 'from': [ingress_nginx, test_pod]}])
        # Release pods (webmail, provisioning and reconcile Jobs) match the management rule.
        for doc in docs:
            if doc['kind'] in ('Deployment', 'StatefulSet', 'Job'):
                self.assertEqual(doc['spec']['template']['metadata']['labels']['app.kubernetes.io/instance'], 'stalwart')
        docs = render({'networkPolicy': {'enabled': True, 'mail': {'from': [relay]}}, 'service': {'ports': {'https': None, 'imaps': None, 'smtps': None}}})
        server = next(d for d in docs if d['kind'] == 'NetworkPolicy')['spec']
        self.assertEqual(server['ingress'][0], {'ports': [{'port': 'smtp', 'protocol': 'TCP'}], 'from': [relay, test_pod]})
        docs = render({'networkPolicy': {'enabled': True, 'mail': {'from': [relay]}}, 'tests': {'enabled': False}})
        self.assertEqual(next(d for d in docs if d['kind'] == 'NetworkPolicy')['spec']['ingress'][0]['from'], [relay])
        self.assertEqual(server['ingress'][1]['from'], [{'podSelector': {'matchLabels': {'app.kubernetes.io/instance': 'stalwart'}}}])
        # An Ingress or HTTPRoute on the management backend needs its controller allowed.
        domain = {'domain': 'example.org'}
        error = render({**domain, 'networkPolicy': {'enabled': True}, 'ingress': {'enabled': True}}, succeeds=False)
        self.assertIn('networkPolicy.management.from', error)
        render({**domain, 'networkPolicy': {'enabled': True}, 'gatewayAPI': {'httpRoute': {'enabled': True, 'parentRefs': [{'name': 'gw'}]}}}, succeeds=False)
        render({**domain, 'networkPolicy': {'enabled': True, 'management': {'from': [ingress_nginx]}}, 'ingress': {'enabled': True}})
        render({**domain, 'networkPolicy': {'enabled': True}, 'ingress': {'enabled': True, 'backend': 'mail'}})

    def test_webmail_branding(self):
        def deployment(docs):
            return next(d for d in docs if d['kind'] == 'Deployment')['spec']['template']

        def env(docs):
            return {e['name']: e.get('value') for e in deployment(docs)['spec']['containers'][0]['env']}

        # Nothing set: Bulwark keeps its defaults, and no ConfigMap or volume is added.
        docs = render({'webmail': {'enabled': True}})
        self.assertFalse(any(name in env(docs) for name in ('FAVICON_URL', 'LOGIN_LOGO_LIGHT_URL', 'DOMAIN_BRANDING')))
        self.assertFalse(any(d['kind'] == 'ConfigMap' and d['metadata']['name'].endswith('-branding') for d in docs))
        self.assertNotIn('branding', [v['name'] for v in deployment(docs)['spec']['volumes']])
        self.assertNotIn('checksum/branding', deployment(docs)['metadata']['annotations'])

        branding = {'files': {'logo.svg': '<svg/>'}, 'binaryFiles': {'favicon.png': 'iVBORw0KGgo='},
                    'favicon': '/branding/custom/favicon.png', 'themeColor': '#571efa',
                    'appLogo': {'light': '/branding/custom/logo.svg'},
                    'login': {'logo': {'light': 'https://cdn.example.org/logo.svg', 'maxHeight': '96px'}, 'layout': 'split',
                              'background': {'dim': 30}, 'companyName': 'Example'},
                    'palette': {'light': {'primary': '#571efa', 'primary-foreground': '#ffffff'}}}
        docs = render({'domain': 'example.org', 'webmail': {'enabled': True, 'branding': branding}})
        values = env(docs)
        self.assertEqual((values['FAVICON_URL'], values['PWA_THEME_COLOR'], values['APP_LOGO_LIGHT_URL'], values['LOGIN_LOGO_LIGHT_URL']),
                         ('/branding/custom/favicon.png', '#571efa', '/branding/custom/logo.svg', 'https://cdn.example.org/logo.svg'))
        self.assertEqual((values['LOGIN_LOGO_MAX_HEIGHT'], values['LOGIN_LAYOUT'], values['LOGIN_BACKGROUND_DIM'], values['LOGIN_COMPANY_NAME']),
                         ('96px', 'split', '30', 'Example'))
        self.assertNotIn('APP_LOGO_DARK_URL', values)
        self.assertEqual(json.loads(values['DOMAIN_BRANDING']),
                         [{'host': 'webmail.example.org', 'palette': {'light': {'primary': '#571efa', 'primary-foreground': '#ffffff'}}}])
        configmap = next(d for d in docs if d['kind'] == 'ConfigMap' and d['metadata']['name'] == 'stalwart-webmail-branding')
        self.assertEqual((configmap['data'], configmap['binaryData']), ({'logo.svg': '<svg/>'}, {'favicon.png': 'iVBORw0KGgo='}))
        template = deployment(docs)
        self.assertIn({'name': 'branding', 'configMap': {'name': 'stalwart-webmail-branding'}}, template['spec']['volumes'])
        self.assertIn({'name': 'branding', 'mountPath': '/app/public/branding/custom', 'readOnly': True},
                      template['spec']['containers'][0]['volumeMounts'])
        checksum = template['metadata']['annotations']['checksum/branding']
        changed = {**branding, 'files': {'logo.svg': '<svg></svg>'}}
        self.assertNotEqual(checksum, deployment(render({'domain': 'example.org', 'webmail': {'enabled': True, 'branding': changed}}))['metadata']['annotations']['checksum/branding'])

        # An existing ConfigMap is mounted as is, without a checksum.
        docs = render({'webmail': {'enabled': True, 'branding': {'existingConfigMap': 'brand', 'files': {'x.svg': '<svg/>'}}}})
        self.assertIn({'name': 'branding', 'configMap': {'name': 'brand'}}, deployment(docs)['spec']['volumes'])
        self.assertNotIn('checksum/branding', deployment(docs)['metadata']['annotations'])
        self.assertFalse(any(d['kind'] == 'ConfigMap' and d['metadata']['name'].endswith('-branding') for d in docs))

        # The palette follows the HTTPRoute's hostnames; a domains entry for a host replaces it.
        palette = {'light': {'primary': '#571efa'}}
        route = {'enabled': True, 'parentRefs': [{'name': 'gw'}], 'hostnames': ['mail.example.org', 'webmail.example.com']}
        docs = render({'webmail': {'enabled': True, 'gatewayAPI': {'httpRoute': route},
                                   'branding': {'palette': palette, 'domains': [{'host': 'Mail.example.org', 'loginCompanyName': 'Own'}]}}})
        self.assertEqual(json.loads(env(docs)['DOMAIN_BRANDING']), [
            {'host': 'Mail.example.org', 'loginCompanyName': 'Own'}, {'host': 'webmail.example.com', 'palette': palette}])
        docs = render({'webmail': {'enabled': True, 'branding': {'domains': [{'host': 'mail.example.org', 'appName': 'Mail'}]}}})
        self.assertEqual(json.loads(env(docs)['DOMAIN_BRANDING']), [{'host': 'mail.example.org', 'appName': 'Mail'}])
        # Bulwark prefers the exact palette entry over a wildcard, so the most specific matching
        # wildcard is merged into it; its palette colours win. Non-matching wildcards stay apart.
        domains = [{'host': '*.org', 'loginCompanyName': 'Broad'},
                   {'host': '*.Example.org', 'loginCompanyName': 'Example', 'appLogoLightUrl': '/branding/custom/x.svg',
                    'palette': {'light': {'accent': '#00ff00', 'primary': '#111111'}}},
                   {'host': '*.example.com', 'loginCompanyName': 'Other'}]
        docs = render({'domain': 'example.org', 'webmail': {'enabled': True, 'branding': {
            'palette': {'light': {'primary': '#571efa', 'primary-foreground': '#ffffff'}, 'dark': {'primary': '#9b7bff'}},
            'domains': domains}}})
        self.assertEqual(json.loads(env(docs)['DOMAIN_BRANDING']), domains + [{
            'host': 'webmail.example.org', 'loginCompanyName': 'Example', 'appLogoLightUrl': '/branding/custom/x.svg',
            'palette': {'light': {'primary': '#111111', 'primary-foreground': '#ffffff', 'accent': '#00ff00'},
                        'dark': {'primary': '#9b7bff'}}}])
        # A wildcard does not match its own apex.
        docs = render({'webmail': {'enabled': True, 'ingress': {'host': 'example.org'},
                                   'branding': {'palette': palette, 'domains': [{'host': '*.example.org', 'appName': 'Sub'}]}}})
        self.assertEqual(json.loads(env(docs)['DOMAIN_BRANDING'])[1], {'host': 'example.org', 'palette': palette})
        error = render({'webmail': {'enabled': True, 'branding': {'palette': palette}}}, succeeds=False)
        self.assertIn('webmail.branding.palette requires the webmail hostname', error)

        for invalid in ({'favicon': 'javascript:alert(1)'}, {'favicon': '//evil.example/x.svg'}, {'themeColor': 'purple'},
                        {'login': {'layout': 'grid'}}, {'login': {'background': {'dim': 90}}},
                        {'palette': {'light': {'primary': 'blue'}}}, {'palette': {'light': {'border': '#000000'}}},
                        {'files': {'../logo.svg': '<svg/>'}}, {'domains': [{'appName': 'no host'}]}):
            render({'domain': 'example.org', 'webmail': {'enabled': True, 'branding': invalid}}, succeeds=False)

    def test_enterprise(self):
        def env(docs):
            return {e['name']: e for e in workload(docs)['spec']['template']['spec']['containers'][0]['env'] or []}

        def enterprise(docs):
            return [line for line in plan_lines(docs) if line['object'] == 'Enterprise']

        docs = render({'provisioning': {'existingSecret': 'admin'}, 'hostname': 'mail.example.org', 'domain': 'example.org'})
        self.assertEqual(enterprise(docs), [])
        self.assertFalse({'STALWART_LICENSE_KEY', 'STALWART_ENTERPRISE_API_KEY'} & set(env(docs)))

        # The license key reaches Stalwart through the environment, never the plan.
        docs = render({'provisioning': {'existingSecret': 'admin'},
                       'enterprise': {'licenseKey': {'existingSecret': 'license'}}})
        self.assertEqual(enterprise(docs), [{'@type': 'update', 'object': 'Enterprise', 'value': {
            'licenseKey': {'@type': 'EnvironmentVariable', 'variableName': 'STALWART_LICENSE_KEY'}}}])
        self.assertEqual(env(docs)['STALWART_LICENSE_KEY']['valueFrom'], {'secretKeyRef': {'name': 'license', 'key': 'license-key'}})
        # With the API key only, the license that Stalwart renews and stores is left alone.
        docs = render({'provisioning': {'existingSecret': 'admin'}, 'enterprise': {'apiKey': {'existingSecret': 'ent', 'secretKey': 'key'}}})
        self.assertEqual(enterprise(docs), [{'@type': 'update', 'object': 'Enterprise', 'value': {
            'apiKey': {'@type': 'EnvironmentVariable', 'variableName': 'STALWART_ENTERPRISE_API_KEY'}}}])
        self.assertEqual(env(docs)['STALWART_ENTERPRISE_API_KEY']['valueFrom'], {'secretKeyRef': {'name': 'ent', 'key': 'key'}})
        self.assertNotIn('STALWART_LICENSE_KEY', env(docs))

        error = render({'enterprise': {'apiKey': {'existingSecret': 'ent'}}}, succeeds=False)
        self.assertIn('provisioning.existingSecret or provisioning.password is required', error)
        error = render({'provisioning': {'existingSecret': 'admin'},
                        'enterprise': {'apiKey': {'existingSecret': 'ent'}, 'licenseKey': {'existingSecret': 'license'}}}, succeeds=False)
        self.assertIn('enterprise.apiKey and enterprise.licenseKey are exclusive', error)

    def test_webui(self):
        def pod(docs):
            return workload(docs)['spec']['template']['spec']

        def job(docs, name):
            return next((d for d in docs if d['kind'] == 'Job' and d['metadata']['name'] == name), None)

        def reconcile_config(docs):
            cm = next(d for d in docs if d['kind'] == 'ConfigMap' and d['metadata']['name'] == 'stalwart-reconcile')
            return json.loads(cm['data']['config.json'])

        admin = {'provisioning': {'existingSecret': 'admin'}}
        # Without credentials nothing can talk to Stalwart: no init container, no Jobs.
        docs = render()
        self.assertNotIn('initContainers', pod(docs))
        self.assertFalse([d for d in docs if d['kind'] == 'Job'])

        # Default (not pinned), with credentials: no bundle in the pods, and a WebUI Job that only
        # gives back Stalwart's upstream URL if the chart pinned it before.
        docs = render(admin)
        self.assertNotIn('initContainers', pod(docs))
        self.assertEqual(reconcile_config(docs)['webui']['mode'], 'restore')
        restore = job(docs, 'stalwart-webui')
        self.assertNotIn('initContainers', restore['spec']['template']['spec'])
        # It awaits no rollout, so any update strategy is fine.
        render({**admin, 'updateStrategy': {'type': 'OnDelete'}})

        # Pinned: the bundle in the pod, and the WebUI Job, not the provisioning plan, switches
        # the URL; nothing else is provisioned, so no provisioning or main reconcile Job.
        admin = {**admin, 'webui': {'pinned': True}}
        docs = render(admin)
        self.assertEqual([line for line in plan_lines(docs) if line['object'] == 'Application'], [])
        self.assertIsNone(job(docs, 'stalwart-provisioning'))
        self.assertIsNone(job(docs, 'stalwart-reconcile'))
        webui = job(docs, 'stalwart-webui')
        self.assertEqual(webui['metadata']['annotations']['helm.sh/hook'], 'post-install,post-upgrade,post-rollback')
        self.assertEqual(webui['metadata']['annotations']['helm.sh/hook-weight'], '20')
        self.assertEqual(webui['spec']['template']['spec']['containers'][0]['command'], ['python3', '-I', '/config/reconcile.py', 'webui'])
        init = pod(docs)['initContainers'][0]
        self.assertEqual(init['name'], 'webui')
        self.assertEqual(init['command'], ['cp', '/webui/webui.zip', '/opt/stalwart/webui/webui-2.3.1.zip'])
        self.assertTrue(init['securityContext']['readOnlyRootFilesystem'])
        self.assertIn({'name': 'webui', 'mountPath': '/opt/stalwart/webui', 'readOnly': True}, pod(docs)['containers'][0]['volumeMounts'])
        self.assertIn({'name': 'webui', 'emptyDir': {'sizeLimit': '16Mi'}}, pod(docs)['volumes'])
        config = reconcile_config(docs)
        # The Job waits for exactly the image the template carries.
        self.assertEqual(config['webui'], {'mode': 'pin', 'version': '2.3.1', 'resourceUrl': 'file:///opt/stalwart/webui/webui-2.3.1.zip', 'image': init['image'],
                                           'bundle': '/bundle/webui.zip', 'podName': 'stalwart-{ordinal}',
                                           'replicaUrl': 'http://stalwart-{ordinal}.stalwart-headless.mail.svc:8080'})
        # The Job gets the same bundle to check what each pod serves.
        bundle = webui['spec']['template']['spec']['initContainers'][0]
        self.assertEqual((bundle['image'], bundle['command']), (init['image'], ['cp', '/webui/webui.zip', '/bundle/webui.zip']))
        self.assertIn({'name': 'bundle', 'mountPath': '/bundle', 'readOnly': True}, webui['spec']['template']['spec']['containers'][0]['volumeMounts'])
        self.assertEqual(config['statefulset'], {'namespace': 'mail', 'name': 'stalwart', 'timeoutSeconds': 600})
        # No settings: the reconcile Job's restart stays off, so the WebUI alone restarts nothing.
        self.assertIsNone(config['restart'])
        # Every pod must get the new bundle before the URL names it: strategies that never
        # finish a rollout are refused while pinned, and allowed when the chart leaves the WebUI.
        render({**admin, 'updateStrategy': {'type': 'OnDelete'}}, succeeds=False)
        render({**admin, 'updateStrategy': {'type': 'RollingUpdate', 'rollingUpdate': {'partition': 1}}}, succeeds=False)
        render({**admin, 'webui': {'pinned': False}, 'updateStrategy': {'type': 'OnDelete'}})
        # A new version is a new file name, which makes Stalwart drop its cached bundle; the Job
        # gets the version to check it against the bundle's manifest.
        docs = render({**admin, 'webui': {'pinned': True, 'image': {'tag': '2.9.0', 'digest': 'sha256:' + 'c' * 64}}})
        config = reconcile_config(docs)
        self.assertEqual((config['webui']['version'], config['webui']['resourceUrl']), ('2.9.0', 'file:///opt/stalwart/webui/webui-2.9.0.zip'))
        self.assertEqual(pod(docs)['initContainers'][0]['command'][-1], '/opt/stalwart/webui/webui-2.9.0.zip')
        # extraInitContainers follow the chart's.
        docs = render({**admin, 'extraInitContainers': [{'name': 'mine', 'image': 'busybox'}]})
        self.assertEqual([c['name'] for c in pod(docs)['initContainers']], ['webui', 'mine'])
        # With other settings both Jobs run, the WebUI Job last.
        docs = render({**admin, 'hostname': 'mail.example.org', 'domain': 'example.org'})
        self.assertIsNotNone(job(docs, 'stalwart-reconcile'))
        self.assertIsNotNone(reconcile_config(docs)['restart'])
        self.assertLess(int(job(docs, 'stalwart-reconcile')['metadata']['annotations']['helm.sh/hook-weight']),
                        int(job(docs, 'stalwart-webui')['metadata']['annotations']['helm.sh/hook-weight']))

        # Pinned without credentials: nothing can switch the URL, so nothing is mounted either.
        docs = render({'webui': {'pinned': True}})
        self.assertNotIn('initContainers', pod(docs))
        self.assertFalse([d for d in docs if d['kind'] == 'Job'])
        render({**admin, 'webui': {'pinned': None}}, succeeds=False)
        render({**admin, 'webui': {'pinned': 'yes'}}, succeeds=False)
        render({**admin, 'webui': {'enabled': True}}, succeeds=False)
        render({**admin, 'webui': {'pinned': True, 'image': {'tag': '../x'}}}, succeeds=False)

    def test_webui_image_published(self):
        # The image is pinned like the others: fill the digest once
        # ghcr.io/s7n-systems/stalwart-webui:<tag> is published (crane digest ...).
        values = yaml.safe_load((ROOT / 'values.yaml').read_text())
        self.assertRegex(values['webui']['image']['digest'], r'^sha256:[a-f0-9]{64}$',
                         'webui.image.digest is empty: publish the stalwart-webui image, then pin its digest in values.yaml and Chart.yaml')

    def test_exchange(self):
        def exchange(docs):
            return [line for line in plan_lines(docs) if line['object'] == 'Exchange']

        admin = {'provisioning': {'existingSecret': 'admin'}}
        # Null by default: the switch stays as set in the WebUI, and no Job is needed for it.
        self.assertEqual(exchange(render(admin)), [])
        self.assertFalse([d for d in render() if d['kind'] == 'Job'])
        self.assertEqual(exchange(render({**admin, 'exchange': {'enabled': True}})),
                         [{'@type': 'update', 'object': 'Exchange', 'value': {'enable': True}}])
        # false is written too, so turning it off in values turns it off in Stalwart.
        self.assertEqual(exchange(render({**admin, 'exchange': {'enabled': False}})),
                         [{'@type': 'update', 'object': 'Exchange', 'value': {'enable': False}}])
        # maxHeartbeat is a Duration in milliseconds.
        self.assertEqual(exchange(render({**admin, 'exchange': {'enabled': True, 'maxHeartbeatSeconds': 540, 'maxDevices': 4}})),
                         [{'@type': 'update', 'object': 'Exchange', 'value': {'enable': True, 'maxHeartbeat': 540000, 'maxDevices': 4}}])
        # A settings change: the reconcile Job restarts Stalwart when it changes.
        self.assertNotEqual(render({**admin, 'exchange': {'enabled': True}}), render({**admin, 'exchange': {'enabled': False}}))
        error = render({'exchange': {'enabled': True}}, succeeds=False)
        self.assertIn('provisioning.existingSecret or provisioning.password is required', error)
        for invalid in ({'enabled': 'yes'}, {'maxHeartbeatSeconds': 30}, {'maxHeartbeatSeconds': 3600}, {'maxDevices': 0}, {'activeSync': True}):
            with self.subTest(exchange=invalid):
                render({**admin, 'exchange': invalid}, succeeds=False)



class ExtrasChecks(unittest.TestCase):
    def test_tls_and_cert_manager(self):
        base = {'hostname': 'mail.example.org', 'domain': 'example.org', 'provisioning': {'existingSecret': 'admin'}}
        docs = render({**base, 'tls': {'enabled': True}})
        self.assertFalse([d for d in docs if d['kind'] == 'Certificate'])
        pod = workload(docs)['spec']['template']['spec']
        self.assertIn({'name': 'tls', 'secret': {'secretName': 'stalwart-tls'}}, pod['volumes'])
        self.assertIn({'name': 'tls', 'mountPath': '/etc/stalwart/tls', 'readOnly': True}, pod['containers'][0]['volumeMounts'])
        lines = plan_lines(docs)
        certificate = next(line for line in lines if line['object'] == 'Certificate')
        self.assertEqual(certificate['matchOn'], ['certificate'])
        self.assertEqual(certificate['value']['chart-tls']['certificate'], {'@type': 'File', 'filePath': '/etc/stalwart/tls/tls.crt'})
        # One update with hostname and domain: Stalwart rejects defaultCertificateId alone.
        settings = [line for line in lines if line['object'] == 'SystemSettings']
        self.assertEqual(settings, [{'@type': 'update', 'object': 'SystemSettings', 'value': {
            'defaultHostname': 'mail.example.org', 'defaultDomainId': '#default-domain', 'defaultCertificateId': '#chart-tls'}}])
        self.assertLess(lines.index(certificate), lines.index(settings[0]))
        # The reload CronJob runs with tls, without certificateReload.enabled.
        self.assertTrue([d for d in docs if d['kind'] == 'CronJob'])

        docs = render({**base, 'tls': {'enabled': True, 'secretName': 'mail-tls', 'certManager': {
            'enabled': True, 'issuerRef': {'name': 'letsencrypt'}, 'dnsNames': ['mail.example.org', 'imap.example.org'],
            'renewBefore': '720h', 'annotations': {'cert-manager.io/owner': 'mail'}}}})
        cert = next(d for d in docs if d['kind'] == 'Certificate')
        self.assertEqual(cert['spec']['secretName'], 'mail-tls')
        self.assertEqual(cert['spec']['dnsNames'], ['mail.example.org', 'imap.example.org'])
        self.assertEqual(cert['spec']['issuerRef'], {'name': 'letsencrypt', 'kind': 'ClusterIssuer', 'group': 'cert-manager.io'})
        self.assertEqual(cert['spec']['privateKey'], {'algorithm': 'ECDSA', 'size': 256, 'rotationPolicy': 'Always'})
        self.assertEqual(cert['spec']['renewBefore'], '720h')
        self.assertNotIn('duration', cert['spec'])
        self.assertEqual(cert['metadata']['annotations'], {'cert-manager.io/owner': 'mail'})
        self.assertIn({'name': 'tls', 'secret': {'secretName': 'mail-tls'}}, workload(docs)['spec']['template']['spec']['volumes'])
        cert = next(d for d in render({**base, 'tls': {'enabled': True, 'certManager': {'enabled': True, 'issuerRef': {'name': 'ca', 'kind': 'Issuer'},
                                                                                        'privateKey': {'algorithm': 'Ed25519'}}}}) if d['kind'] == 'Certificate')
        self.assertEqual(cert['spec']['dnsNames'], ['mail.example.org'])
        self.assertNotIn('size', cert['spec']['privateKey'])
        # The key size follows the algorithm unless set; incompatible sizes fail the schema.
        def key(private_key):
            values = {**base, 'tls': {'enabled': True, 'certManager': {'enabled': True, 'issuerRef': {'name': 'ca'}, 'privateKey': private_key}}}
            return next(d for d in render(values) if d['kind'] == 'Certificate')['spec']['privateKey']
        self.assertEqual(key({'algorithm': 'RSA'})['size'], 2048)
        self.assertEqual(key({'algorithm': 'RSA', 'size': 4096})['size'], 4096)
        self.assertEqual(key({'size': 384})['size'], 384)
        for private_key in [{'algorithm': 'RSA', 'size': 256}, {'algorithm': 'ECDSA', 'size': 2048}, {'size': 512}]:
            with self.subTest(private_key=private_key):
                render({**base, 'tls': {'enabled': True, 'certManager': {'enabled': True, 'issuerRef': {'name': 'ca'}, 'privateKey': private_key}}}, succeeds=False)

        for invalid, message in [
            ({'domain': 'example.org', 'provisioning': {'existingSecret': 'admin'}, 'tls': {'enabled': True}}, 'tls.enabled requires hostname'),
            ({**base, 'tls': {'certManager': {'enabled': True, 'issuerRef': {'name': 'x'}}}}, 'requires tls.enabled'),
            ({**base, 'tls': {'enabled': True, 'certManager': {'enabled': True}}}, 'issuerRef.name is required'),
            ({'hostname': 'mail.example.org', 'domain': 'example.org', 'tls': {'enabled': True}}, 'provisioning.existingSecret or provisioning.password'),
        ]:
            with self.subTest(message=message):
                self.assertIn(message, render(invalid, succeeds=False))

    def test_helm_test_pod(self):
        docs = render({'hostname': 'mail.example.org', 'domain': 'example.org', 'provisioning': {'existingSecret': 'admin'},
                       'service': {'ports': {'https': None, 'sieve': {'port': 4190, 'containerPort': 4190, 'protocol': 'TCP'},
                                             'custom': {'port': 2525, 'containerPort': 2525, 'protocol': 'TCP'}}},
                       'webmail': {'enabled': True}})
        pod = next(d for d in docs if d['kind'] == 'Pod')
        self.assertEqual(pod['metadata']['name'], 'stalwart-test')
        self.assertEqual(pod['metadata']['annotations'], {'helm.sh/hook': 'test', 'helm.sh/hook-delete-policy': 'before-hook-creation,hook-succeeded'})
        self.assertEqual(pod['metadata']['labels']['app.kubernetes.io/component'], 'test')
        container = pod['spec']['containers'][0]
        self.assertTrue(container['image'].startswith('docker.io/library/python@sha256:'))
        self.assertEqual(container['args'], [(ROOT / 'files' / 'helm-test.py').read_text()])
        checks = {c['name']: c for c in json.loads(next(e['value'] for e in container['env'] if e['name'] == 'CHECKS'))}
        self.assertEqual(sorted(checks), ['custom', 'imaps', 'management', 'sieve', 'smtp', 'smtps', 'webmail'])
        self.assertEqual(checks['management']['url'], 'http://stalwart-management.mail.svc:8080/healthz/ready')
        self.assertEqual(checks['webmail']['url'], 'http://stalwart-webmail.mail.svc:3000/api/health')
        self.assertEqual({k: checks['imaps'][k] for k in ('host', 'port', 'tls', 'greeting', 'sni')},
                         {'host': 'stalwart.mail.svc', 'port': 993, 'tls': True, 'greeting': '* OK', 'sni': 'mail.example.org'})
        self.assertEqual((checks['smtp']['tls'], checks['smtp']['greeting']), (False, '220'))
        self.assertEqual((checks['custom']['tls'], checks['custom']['greeting']), (False, ''))
        # Recovery mode: only the management listener is open.
        docs = render({'recoveryMode': {'enabled': True}})
        container = next(d for d in docs if d['kind'] == 'Pod')['spec']['containers'][0]
        self.assertEqual([c['name'] for c in json.loads(container['env'][0]['value'])], ['management'])
        self.assertFalse([d for d in render({'tests': {'enabled': False}}) if d['kind'] == 'Pod'])

    def test_scheduling_extras(self):
        sidecar = {'name': 'shipper', 'image': 'example.org/shipper@sha256:' + '0' * 64}
        docs = render({'priorityClassName': 'mail', 'sidecars': [sidecar], 'persistence': {'enabled': True, 'retentionPolicy': {'whenScaled': 'Delete'}},
                       'service': {'type': 'LoadBalancer', 'loadBalancerClass': 'service.k8s.aws/nlb'},
                       'webmail': {'enabled': True, 'priorityClassName': 'web', 'sidecars': [sidecar], 'service': {'type': 'LoadBalancer', 'loadBalancerClass': 'lb'}}})
        statefulset = workload(docs)
        self.assertEqual(statefulset['spec']['persistentVolumeClaimRetentionPolicy'], {'whenScaled': 'Delete'})
        self.assertEqual(statefulset['spec']['template']['spec']['priorityClassName'], 'mail')
        self.assertEqual([c['name'] for c in statefulset['spec']['template']['spec']['containers']], ['stalwart', 'shipper'])
        deployment = next(d for d in docs if d['kind'] == 'Deployment')
        self.assertEqual(deployment['spec']['template']['spec']['priorityClassName'], 'web')
        self.assertEqual([c['name'] for c in deployment['spec']['template']['spec']['containers']], ['webmail', 'shipper'])
        services = {d['metadata']['name']: d['spec'] for d in docs if d['kind'] == 'Service'}
        self.assertEqual(services['stalwart']['loadBalancerClass'], 'service.k8s.aws/nlb')
        self.assertEqual(services['stalwart-webmail']['loadBalancerClass'], 'lb')
        # Defaults add nothing, and loadBalancerClass only applies to LoadBalancer Services.
        docs = render({'service': {'loadBalancerClass': 'x'}, 'webmail': {'enabled': True}})
        self.assertNotIn('persistentVolumeClaimRetentionPolicy', workload(docs)['spec'])
        self.assertNotIn('priorityClassName', workload(docs)['spec']['template']['spec'])
        self.assertFalse(any('loadBalancerClass' in d['spec'] for d in docs if d['kind'] == 'Service'))
        render({'persistence': {'retentionPolicy': {'whenDeleted': 'Keep'}}}, succeeds=False)

    def test_artifact_hub_images_match_values(self):
        chart = yaml.safe_load((ROOT / 'Chart.yaml').read_text())
        listed = sorted(entry['image'] for entry in yaml.safe_load(chart['annotations']['artifacthub.io/images']))
        values = yaml.safe_load((ROOT / 'values.yaml').read_text())
        roots = [values['image'], values['provisioning']['image'], values['provisioning']['reconcile']['image'], values['webui']['image'], values['webmail']['image']]
        self.assertEqual(listed, sorted(f"{r['registry']}/{r['repository']}:{r['tag']}@{r['digest']}" for r in roots))
        self.assertEqual(chart['appVersion'], values['image']['tag'])
        for key in ('artifacthub.io/changes', 'artifacthub.io/links'):
            self.assertIsInstance(yaml.safe_load(chart['annotations'][key]), list)



def load_helm_test():
    import importlib.util
    spec = importlib.util.spec_from_file_location('helm_test', ROOT / 'files' / 'helm-test.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HelmTestScriptChecks(unittest.TestCase):
    """files/helm-test.py against local servers."""

    @classmethod
    def setUpClass(cls):
        cls.script = load_helm_test()

    def serve(self, handler):
        import socket
        import threading
        server = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(server.close)

        def run():
            connection, _ = server.accept()
            with connection:
                handler(connection)
        threading.Thread(target=run, daemon=True).start()
        return server.getsockname()[1]

    def test_fragmented_greeting(self):
        import time

        def handler(connection):
            for byte in b'22':
                connection.sendall(bytes([byte]))
                time.sleep(0.05)
            connection.sendall(b'0 mail.example.org ESMTP\r\n250 more\r\n')
        port = self.serve(handler)
        result = self.script.tcp({'host': '127.0.0.1', 'port': port, 'greeting': '220'})
        self.assertEqual(result, 'connected, 220 mail.example.org ESMTP')

    def test_wrong_and_missing_greeting(self):
        port = self.serve(lambda c: c.sendall(b'554 go away\r\n'))
        with self.assertRaisesRegex(RuntimeError, "'554 go away'"):
            self.script.tcp({'host': '127.0.0.1', 'port': port, 'greeting': '220'})
        port = self.serve(lambda c: None)   # closes without a greeting
        with self.assertRaisesRegex(RuntimeError, "got ''"):
            self.script.tcp({'host': '127.0.0.1', 'port': port, 'greeting': '220'})

    def test_http_requires_exactly_200(self):
        def answer(status, headers=''):
            def handler(connection):
                connection.recv(4096)
                connection.sendall(f'HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n{headers}\r\n'.encode())
            return f'http://127.0.0.1:{self.serve(handler)}/'
        self.assertEqual(self.script.http({'url': answer('200 OK')}), 'HTTP 200')
        for status, headers in [('204 No Content', ''), ('302 Found', 'Location: http://127.0.0.1:1/\r\n'), ('503 Service Unavailable', '')]:
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, 'expected HTTP 200, got ' + status[:3]):
                self.script.http({'url': answer(status, headers)})

    def test_main_reports_failures(self):
        import contextlib
        import io
        port = self.serve(lambda c: c.sendall(b'* OK ready\r\n'))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = self.script.main([{'name': 'imap', 'type': 'tcp', 'host': '127.0.0.1', 'port': port, 'greeting': '* OK'},
                                     {'name': 'closed', 'type': 'tcp', 'host': '127.0.0.1', 'port': 1}])
        self.assertEqual(code, 1)
        self.assertIn('ok    imap: connected, * OK ready', output.getvalue())
        self.assertIn('FAIL  closed:', output.getvalue())
        self.assertIn('1 check(s) failed', output.getvalue())



def render_notes(values=None):
    """templates/NOTES.txt as installs print it. helm template skips NOTES.txt, so a copy of the
    chart wraps it in a define and prints that from a template."""
    import shutil
    with tempfile.TemporaryDirectory() as directory:
        chart = Path(directory) / 'stalwart'
        shutil.copytree(ROOT, chart, ignore=shutil.ignore_patterns('.git', 'tests', '__pycache__', 'rendered*', 'dist', '.claude', '.codex', '.agents', '.qwen'))
        notes = (chart / 'templates' / 'NOTES.txt').read_text()
        (chart / 'templates' / '_notescheck.tpl').write_text('{{- define "notescheck" -}}\n' + notes + '\n{{- end -}}\n')
        (chart / 'templates' / 'notescheck.yaml').write_text('notes: {{ include "notescheck" . | toJson }}\n')
        settings = {'dataStore': {'backend': 'rocksdb'}, 'blobStore': {'backend': 'existing'}, 'logging': {'console': {'enabled': False}},
                    'persistence': {'enabled': True}, **(values or {})}
        (Path(directory) / 'values.yaml').write_text(yaml.safe_dump(settings))
        result = subprocess.run(['helm', 'template', 'stalwart', str(chart), '--namespace', 'mail', '-f', str(Path(directory) / 'values.yaml'),
                                 '--show-only', 'templates/notescheck.yaml'], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return yaml.safe_load(result.stdout)['notes']


class FollowUpChecks(unittest.TestCase):
    def test_autoscaling_requests_on_every_container(self):
        scaling = {'enabled': True, 'maxReplicas': 3, 'targetCPUUtilizationPercentage': 70}
        multi = {'dataStore': {'backend': 'postgresql', 'postgresql': {'host': 'pg', 'existingSecret': 'pg'}},
                 'coordinator': {'externallyManaged': True}, 'autoscaling': scaling}
        requests = {'requests': {'cpu': '10m', 'memory': '16Mi'}}
        sidecar = {'name': 'shipper', 'image': 'x'}
        native = {'name': 'proxy', 'image': 'x', 'restartPolicy': 'Always'}
        error = render({**multi, 'sidecars': [sidecar]}, succeeds=False)
        self.assertIn('set requests.cpu (or limits.cpu) for sidecars shipper', error)
        error = render({**multi, 'extraInitContainers': [native]}, succeeds=False)
        self.assertIn('extraInitContainers proxy (a native sidecar)', error)
        # Ordinary init containers finish before the pod runs; raw metrics replace the targets.
        render({**multi, 'sidecars': [{**sidecar, 'resources': requests}], 'extraInitContainers': [{'name': 'seed', 'image': 'x'}, {**native, 'resources': requests}]})
        render({**multi, 'sidecars': [sidecar], 'autoscaling': {**scaling, 'targetCPUUtilizationPercentage': None,
                                                               'metrics': [{'type': 'Pods', 'pods': {'metric': {'name': 'connections'}, 'target': {'type': 'AverageValue', 'averageValue': '100'}}}]}})
        error = render({**multi, 'sidecars': [{**sidecar, 'resources': {'requests': {'cpu': '1m'}}}],
                        'autoscaling': {**scaling, 'targetMemoryUtilizationPercentage': 80}}, succeeds=False)
        self.assertIn('set requests.memory (or limits.memory) for sidecars shipper', error)
        # A limit alone counts: Kubernetes sets the request to the limit.
        limited = {'limits': {'cpu': '100m', 'memory': '64Mi'}}
        render({**multi, 'sidecars': [{**sidecar, 'resources': limited}], 'extraInitContainers': [{**native, 'resources': limited}],
                'autoscaling': {**scaling, 'targetMemoryUtilizationPercentage': 80}})
        render({**multi, 'resources': {'requests': None, 'limits': {'cpu': '1', 'memory': '1Gi'}}})
        self.assertIn('set requests.cpu (or limits.cpu) for resources', render({**multi, 'resources': {'requests': {'cpu': None}}}, succeeds=False))
        # The webmail, with its own prefix.
        webmail = {'enabled': True, 'adminPassword': {'value': 'x'}, 'sessionSecret': {'existingSecret': 's'},
                   'sharedStore': {'existingSecret': 'valkey'}, 'autoscaling': {'enabled': True, 'maxReplicas': 3}}
        error = render({'webmail': {**webmail, 'sidecars': [sidecar]}}, succeeds=False)
        self.assertIn('webmail.autoscaling scales on cpu', error)
        self.assertIn('webmail.sidecars shipper', error)
        render({'webmail': {**webmail, 'sidecars': [{**sidecar, 'resources': requests}]}})
        render({'webmail': {**webmail, 'sidecars': [{**sidecar, 'resources': limited}], 'extraInitContainers': [{**native, 'resources': {'limits': {'cpu': '50m'}}}]}})
        self.assertIn('webmail.extraInitContainers proxy (a native sidecar)', render({'webmail': {**webmail, 'extraInitContainers': [native]}}, succeeds=False))

    def test_existing_claim(self):
        docs = render({'persistence': {'enabled': True, 'existingClaim': 'restored', 'retentionPolicy': {'whenDeleted': 'Delete'}}})
        statefulset = workload(docs)
        self.assertNotIn('volumeClaimTemplates', statefulset['spec'])
        self.assertNotIn('persistentVolumeClaimRetentionPolicy', statefulset['spec'])
        self.assertIn({'name': 'data', 'persistentVolumeClaim': {'claimName': 'restored'}}, statefulset['spec']['template']['spec']['volumes'])
        statefulset = workload(render({'persistence': {'enabled': True, 'retentionPolicy': {'whenDeleted': 'Delete'}}}))
        self.assertEqual(statefulset['spec']['volumeClaimTemplates'][0]['metadata']['name'], 'data')
        self.assertEqual(statefulset['spec']['persistentVolumeClaimRetentionPolicy'], {'whenDeleted': 'Delete'})
        error = render({'dataStore': {'backend': 'postgresql', 'postgresql': {'host': 'pg', 'existingSecret': 'pg'}}, 'replicaCount': 2,
                        'coordinator': {'externallyManaged': True}, 'persistence': {'enabled': True, 'existingClaim': 'restored'}}, succeeds=False)
        self.assertIn('persistence.existingClaim supports one replica only', error)

    def test_webmail_topology_spread(self):
        spread = [{'maxSkew': 1, 'topologyKey': 'topology.kubernetes.io/zone', 'whenUnsatisfiable': 'ScheduleAnyway',
                   'labelSelector': {'matchLabels': {'app.kubernetes.io/component': 'webmail'}}}]
        deployment = next(d for d in render({'webmail': {'enabled': True, 'topologySpreadConstraints': spread}}) if d['kind'] == 'Deployment')
        self.assertEqual(deployment['spec']['template']['spec']['topologySpreadConstraints'], spread)
        deployment = next(d for d in render({'webmail': {'enabled': True}}) if d['kind'] == 'Deployment')
        self.assertNotIn('topologySpreadConstraints', deployment['spec']['template']['spec'])

    def test_notes(self):
        notes = render_notes()
        self.assertIn('Stalwart v', notes)
        self.assertIn('port-forward svc/stalwart-management 8080:8080', notes)
        self.assertIn('helm test stalwart --namespace mail', notes)
        # Not pinned (the default) needs no warning; pinned without credentials gets one.
        self.assertNotIn('WARNING', notes)
        self.assertIn('webui.pinned needs provisioning credentials', render_notes({'webui': {'pinned': True}}))
        self.assertNotIn('WARNING', render_notes({'adminAccount': {'enabled': True, 'domain': 'example.org'}}))
        notes = render_notes({'recoveryMode': {'enabled': True}, 'recoveryAdmin': {'enabled': True, 'password': 'x'}})
        self.assertIn('RECOVERY MODE', notes)
        self.assertNotIn('Mail ports', notes)
        self.assertNotIn('recoveryAdmin is still enabled', notes)
        # The scheme follows the Ingress tls entries: exact, one-label wildcard, none.
        ingress = {'domain': 'example.org', 'ingress': {'enabled': True, 'tls': [{'hosts': ['mail.example.org']}]},
                   'webmail': {'enabled': True, 'ingress': {'enabled': True, 'tls': [{'hosts': ['*.example.org']}]}}}
        notes = render_notes(ingress)
        self.assertIn('https://mail.example.org/', notes)
        self.assertIn('https://webmail.example.org/', notes)
        notes = render_notes({'domain': 'example.org', 'ingress': {'enabled': True, 'hosts': [{'host': 'a.mail.example.org', 'paths': [{'path': '/', 'pathType': 'Prefix'}]}],
                                                                   'tls': [{'hosts': ['*.example.org']}]}})
        self.assertIn('http://a.mail.example.org/', notes)
        notes = render_notes({'gatewayAPI': {'httpRoute': {'enabled': True, 'parentRefs': [{'name': 'gw'}], 'hostnames': ['mail.example.org']}}})
        self.assertIn("mail.example.org\n  over the Gateway's listeners", notes)
        self.assertNotIn('://mail.example.org', notes)
        # Mail exposure hints.
        self.assertIn('expose the mail ports with service.type', render_notes())
        self.assertIn('get svc stalwart', render_notes({'service': {'type': 'LoadBalancer'}}))
        self.assertNotIn('expose the mail ports', render_notes({'gatewayAPI': {'tcpRoutes': {'smtp': {'parentRefs': [{'name': 'gw'}]}}}}))
        # TLS from cert-manager.
        notes = render_notes({'hostname': 'mail.example.org', 'domain': 'example.org', 'provisioning': {'existingSecret': 'admin'},
                              'tls': {'enabled': True, 'certManager': {'enabled': True, 'issuerRef': {'name': 'le'}}}})
        self.assertIn('certificate in Secret stalwart-tls for mail.example.org', notes)
        self.assertIn('get certificate stalwart', notes)
        self.assertIn('logs job/stalwart-provisioning', notes)

    def test_notes_warnings(self):
        notes = render_notes({'persistence': {'enabled': False}, 'recoveryAdmin': {'enabled': True, 'existingSecret': 'admin'}})
        self.assertIn('persistence.enabled is false', notes)
        self.assertIn('recoveryAdmin is still enabled', notes)
        self.assertNotIn('plain values', notes)
        notes = render_notes({'provisioning': {'password': 'x'}, 'extraSecretEnv': {'TOKEN': 'y'},
                              'blobStore': {'backend': 's3', 's3': {'bucket': 'b', 'accessKeyId': 'a', 'secretKey': 'b'}},
                              'webmail': {'enabled': True, 'sharedStore': {'url': 'redis://valkey:6379', 'allowNoPassword': True}}})
        warning = next(line for line in notes.splitlines() if 'plain values' in line)
        for name in ('provisioning.password', 'extraSecretEnv', 'blobStore.s3.accessKeyId/secretKey', 'webmail.sharedStore.url'):
            self.assertIn(name, warning)
        self.assertIn('allowNoPassword is set', notes)
        # Webmail values of a disabled webmail are not in use.
        self.assertNotIn('plain values', render_notes({'webmail': {'adminPassword': {'value': 'x'}}}))


if __name__ == '__main__':
    unittest.main()
