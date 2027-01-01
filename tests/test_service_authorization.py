"""Offline regression tests for Skylight domain-service authorization.

Run from the repository root:
    python -m unittest discover -s tests -p test_service_authorization.py -v

The real registration, guard, resolver and action functions are loaded directly
from the integration's AST, without importing Home Assistant or the vendor API.
Test calls represent already validated ServiceCall data. HA dispatch, schemas,
permission-policy implementation, filesystem and vendor operations are stubbed.
"""
from __future__ import annotations

import ast
import logging
import math
import mimetypes
import re
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace as NS

from test_write_error_translation import load_raise_write_error

SOURCE = Path(__file__).resolve().parents[1]
EXPECTED_METHODS = {
    'create_event': 'create_calendar_event', 'update_event': 'update_calendar_event', 'delete_event': 'delete_calendar_event', 'create_chore': 'create_chores', 'create_task': 'create_task_box_item',
    'create_list': 'create_list', 'delete_list': 'delete_list', 'delete_chore': 'delete_chore',
    'create_reward': 'create_reward', 'redeem_reward': 'redeem_reward',
    'add_stars': 'adjust_reward_points', 'remove_stars': 'adjust_reward_points',
    'create_recipe': 'create_recipe', 'plan_meal': 'create_meal_sitting',
    'add_recipe_to_grocery_list': 'add_recipe_to_grocery_list',
    'upload_media': 'upload_media', 'update_chore': 'update_chore',
    'complete_chore': 'complete_chore',
    'delete_photo': 'delete_photo',
}

def load_chore_ids():
    # chore_ids.py has no Home Assistant imports, so load it straight from its
    # file; importing it as a package member would run the package __init__.
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'skylight_chore_ids', SOURCE / 'custom_components/skylight/chore_ids.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HomeAssistantError(Exception):
    def __init__(self, *args, **kwargs): super().__init__(*args)
class Unauthorized(HomeAssistantError): pass
class UnknownUser(Unauthorized): pass
class SkylightAPIError(Exception): pass
class SkylightAuthError(Exception): pass


def load_exact_nodes():
    target = SOURCE / 'custom_components/skylight/__init__.py'
    tree = ast.parse(target.read_text(encoding='utf-8'))
    function_names = {'_resolve_entry', '_resolve_assignees', '_async_authorize_frame_write', '_make_write_handler', '_async_register_services', '_warn_deprecated_field', '_event_window', '_create_event', '_update_event', '_delete_event', '_get_events', '_event_category_ids', '_source_calendar_list', '_resolve_calendar', '_calendar_target', '_get_calendars', '_get_rewards', '_reward_category_id', '_create_chore', '_update_chore', '_complete_chore', '_create_task', '_create_list', '_delete_list', '_delete_chore', '_create_reward', '_redeem_reward', '_star_recipients', '_add_stars', '_remove_stars', '_create_recipe', '_plan_meal', '_add_recipe_to_grocery', '_delete_photo', '_get_photos', '_get_recipes'}
    nodes = []
    for node in tree.body:
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (node.name in function_names or node.name == '_list_color')) or (
            isinstance(node, ast.ClassDef) and node.name in {'UploadPathNotAllowed', 'UploadTooLarge'}
        ) or (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in {'_DEFAULT_LIST_COLOR', '_HEX_RE', 'MAX_UPLOAD_BYTES', '_PHOTOS_DETAIL_BUDGET_SECONDS'} for t in node.targets)):
            nodes.append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and (t.id.startswith('SERVICE_') or t.id in {'_ALLOWED_EXTS', '_WRITE_SERVICES', '_WRITE_SERVICES_WITH_RESPONSE', 'DEPRECATED_FIELDS_WARNED', '_ALL_SERVICES', 'REDEEMED_WINDOW'}) for t in targets):
                nodes.append(node)
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    scope = {'re': re, 'math': math, 'DOMAIN': 'skylight', 'POLICY_CONTROL': 'control', 'CHORE_COMPLETE_STATUSES': frozenset({'complete', 'completed'}), 'frame_plus': __import__('test_api_http').load_api_module().frame_plus, 'HomeAssistantError': HomeAssistantError, 'Unauthorized': Unauthorized, 'UnknownUser': UnknownUser, 'SkylightAPIError': SkylightAPIError, 'SkylightAuthError': SkylightAuthError, 'raise_write_error': load_raise_write_error(HomeAssistantError), 'date': date, 'timedelta': __import__('datetime').timedelta, 'datetime': datetime, 'SupportsResponse': NS(ONLY='only', OPTIONAL='optional', NONE='none'), 'dt_util': NS(now=lambda: datetime(2025,1,1), get_default_time_zone=lambda: 'UTC'), 'mimetypes': mimetypes,            '_LOGGER': logging.getLogger('offline'), 'asyncio': __import__('asyncio'), 'split_chore_uid': load_chore_ids().split_chore_uid}
    for node in ast.walk(module):
        if isinstance(node, ast.Name) and node.id.endswith('_SCHEMA'):
            scope[node.id] = object()
    exec(compile(module, str(target), 'exec'), scope)
    return scope


class Rig:
    def __init__(self, scope, *, uid='reader', active=True, admin=False, allowed=(), registry=True, two_frames=False, path_allowed=True, read_error=None, exists=True, size=1024, read_data=b'fake'):
        self.log = []
        self.scope = dict(scope)
        self.scope['os'] = NS(fstat=lambda fd: NS(st_size=size))  # the size check reads the open handle
        self.uid = uid
        self.registry_queries = []
        log = self.log
        class API:
            def __getattr__(self, method):
                async def invoke(*args, **kwargs):
                    log.append(('api', method, args, kwargs))
                    if method == 'get_chores': return {'data': [{'id':'12345', 'attributes': {'status':'pending', 'up_for_grabs':True}}]}
                    if method == 'get_categories': return {'data': [{'id':'fake-person', 'attributes': {'label':'Alex', 'linked_to_profile':True}}]}
                    if method == 'get_colors': return {'data': [{'name': 'Cyan', 'hex': '#A8D4D3'}]}  # create_list resolves its colour first
                    if method == 'get_frames': return [{'id': 'frame_a', 'name': 'Frame A', 'plus': True, 'trialing': False, 'trial_expires_at': None, 'plus_trial_offers': []}]  # remove_stars checks Plus first (account-wide call)
                    return {'data': {'message_ids': ['fake']}}
                return invoke
        class Coordinator:
            async def async_request_refresh(self): log.append(('refresh',))
        class Permissions:
            def check_entity(self, entity, policy):
                log.append(('permission', entity, policy))
                return entity in allowed and policy == 'control'
        async def get_user(user_id):
            log.append(('user', user_id))
            return None if user_id == 'unknown' else NS(is_active=active, is_admin=admin, permissions=Permissions())
        rig = self
        class Registry:
            def async_get_entity_id(self, domain, platform, unique):
                rig.registry_queries.append((domain, platform, unique))
                return {'skylight_frame_a_calendar': 'calendar.a', 'skylight_frame_b_calendar': 'calendar.b'}.get(unique) if registry else None
        class FakePath:
            def __init__(self, value): log.append(('file', 'construct')); self.value = value
            def expanduser(self): log.append(('file', 'expand')); return self
            def is_file(self): log.append(('file', 'stat')); return exists
            def stat(self): return NS(st_size=size)
            def open(self, *a, **k): log.append(('file', 'open')); return self
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def fileno(self): return 0
            def read(self, n=-1):
                log.append(('file', 'read', n))
                if read_error is not None: raise read_error
                return read_data
            @property
            def suffix(self): log.append(('file', 'suffix')); return '.jpg'
            @property
            def name(self): return 'fake.jpg'
            def __str__(self): return '/fake.jpg'
            def read_bytes(self):  # the old unbounded path; the handler must no longer call it
                log.append(('file', 'read', -1)); return read_data
        class Services:
            def __init__(self): self.handlers = {}; self.schemas = {}
            def has_service(self, domain, name): return (domain, name) in self.handlers
            def async_register(self, domain, name, handler, schema, **_):
                self.handlers[domain, name] = handler; self.schemas[domain, name] = schema
        def allowed_path(path): log.append(('file', 'allowlist')); return path_allowed
        async def executor(fn): log.append(('executor',)); return fn()
        entry = lambda frame: {'frame_id': frame, 'api': API(), 'calendar_coordinator': Coordinator(), 'sensor_coordinator': Coordinator(), 'lists_coordinator': Coordinator(), 'photos_coordinator': Coordinator()}
        entries = {'a': entry('frame_a')}
        if two_frames: entries['b'] = entry('frame_b')
        self.hass = NS(data={'skylight': entries}, auth=NS(async_get_user=get_user), services=Services(), config=NS(is_allowed_path=allowed_path), async_add_executor_job=executor)
        self.scope.update(er=NS(async_get=lambda _: Registry()), Path=FakePath)
        # Functions reference their original exec globals, so re-execute their
        # unchanged exact AST code objects into this rig's isolated namespace.
        import types
        for name, value in scope.items():
            # Only functions exec'd from the integration source; helpers loaded
            # from their own module (split_chore_uid) keep their own globals.
            if isinstance(value, types.FunctionType) and value.__globals__ is scope:
                self.scope[name] = types.FunctionType(value.__code__, self.scope, name, value.__defaults__, value.__closure__)
        self.scope['_WRITE_SERVICES'] = tuple((name, schema, key, self.scope[action.__name__]) for name, schema, key, action in scope['_WRITE_SERVICES'])
        self.scope['_async_register_services'](self.hass)

    async def call(self, service, frame=None):
        data = {'summary':'offline', 'routine':False, 'up_for_grabs':False, 'label':'offline', 'kind':'to_do', 'list_id':'list', 'chore_id':'12345', 'emoji':'🧹', 'reward_points':1, 'start':date(2025,1,1), 'event_id':'ev1', 'category_id':'fake-person', 'name':'reward', 'point_value':1, 'respawn_on_redemption':False, 'reward_id':'reward', 'date':date(2025,1,1), 'meal_category_id':'meal', 'recipe_id':'recipe', 'file_path':'/fake.jpg', 'assignees':['Alex'], 'photo_id':'1234567', 'limit':25, 'stars':1, 'who':['Alex']}
        if frame is not None: data['frame_id'] = frame
        # Nonempty assignees force the pre-write categories API path.
        await self.hass.services.handlers['skylight', service](NS(service=service, data=data, context=NS(user_id=self.uid)))

    def effects(self): return [x for x in self.log if x[0] in {'api', 'refresh', 'file', 'executor'}]


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.scope = load_exact_nodes()

    def test_registration_inventory_and_idempotence(self):
        rig = Rig(self.scope)
        # get_events, get_meals, get_recipes, get_rewards, get_calendars and get_photos are read-only (response actions), so they aren't in the write inventory.
        self.assertEqual(set(name for domain, name in rig.hass.services.handlers), set(EXPECTED_METHODS) | {'get_events', 'get_meals', 'get_recipes', 'get_rewards', 'get_calendars', 'get_photos'})
        self.assertEqual(len(self.scope['_WRITE_SERVICES']), len(EXPECTED_METHODS) - 1)
        before = dict(rig.hass.services.handlers)
        rig.scope['_async_register_services'](rig.hass)
        self.assertEqual(before, rig.hass.services.handlers)
        self.assertEqual(len(rig.hass.services.schemas), len(EXPECTED_METHODS) + 6)

    def test_registry_key_uses_actual_aggregate_calendar_constructor(self):
        tree = ast.parse((SOURCE / 'custom_components/skylight/calendar.py').read_text(encoding='utf-8'))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'SkylightAggregateCalendar')
        assignments = [n for n in ast.walk(cls) if isinstance(n, ast.Assign) and any(isinstance(t, ast.Attribute) and t.attr == '_attr_unique_id' for t in n.targets)]
        self.assertEqual(len(assignments), 1)
        key = eval(compile(ast.Expression(assignments[0].value), '<actual calendar.py>', 'eval'), {'frame_id':'frame_a'})
        self.assertEqual(key, 'skylight_frame_a_calendar')


class UploadPathPolicyTests(unittest.IsolatedAsyncioTestCase):
    """The upload allowlist check runs inside the executor job, before any
    stat or read, and its rejection names the real allowed locations."""
    @classmethod
    def setUpClass(cls):
        cls.scope = load_exact_nodes()

    async def test_disallowed_path_is_refused_before_any_stat_or_read(self):
        rig = Rig(self.scope, uid='owner', admin=True, path_allowed=False)
        with self.assertRaises(HomeAssistantError) as ctx:
            await rig.call('upload_media')
        self.assertIn('allowlist_external_dirs', str(ctx.exception))
        self.assertIn('/config/www', str(ctx.exception))
        file_steps = [x[1] for x in rig.log if x[0] == 'file' and x[1] in ('allowlist', 'stat', 'read')]
        self.assertEqual(file_steps, ['allowlist'])
        self.assertFalse(any(x[0] == 'api' for x in rig.log), rig.log)

    async def test_allowed_path_checks_then_reads_then_uploads(self):
        rig = Rig(self.scope, uid='owner', admin=True)
        await rig.call('upload_media')
        file_steps = [x[1] for x in rig.log if x[0] == 'file' and x[1] in ('allowlist', 'stat', 'open', 'read')]
        self.assertEqual(file_steps, ['allowlist', 'stat', 'open', 'read'])
        # Execution-order witness: the allowlist check happens after the job
        # is handed to the executor, i.e. inside the job, not before it.
        self.assertLess(rig.log.index(('executor',)), rig.log.index(('file', 'allowlist')))
        # The read is bounded at the cap, never a slurp.
        self.assertEqual(next(x for x in rig.log if x[:2] == ('file', 'read'))[2], 50 * 1024 * 1024 + 1)
        self.assertIn('upload_media', [x[1] for x in rig.log if x[0] == 'api'])

    async def test_a_file_that_grows_past_the_cap_between_stat_and_read_is_still_refused(self):
        # fstat says 1 KB, the handle returns more than the cap: the bounded
        # read plus the length check refuse it anyway. The cap is lowered in
        # this rig's scope so the test need not build 50 MB of bytes.
        rig = Rig(self.scope, uid='owner', admin=True, size=1024, read_data=b'x' * 17)
        rig.scope['MAX_UPLOAD_BYTES'] = 16
        with self.assertRaises(HomeAssistantError) as ctx:
            await rig.call('upload_media')
        self.assertIn('limited to', str(ctx.exception))
        self.assertFalse(any(x[0] == 'api' for x in rig.log), rig.log)

    async def test_an_oversized_file_is_refused_before_it_is_read(self):
        rig = Rig(self.scope, uid='owner', admin=True, size=50 * 1024 * 1024 + 1)
        with self.assertRaises(HomeAssistantError) as ctx:
            await rig.call('upload_media')
        self.assertIn('50 MB', str(ctx.exception))
        self.assertFalse(any(x[:2] == ('file', 'read') for x in rig.log))
        self.assertFalse(any(x[0] == 'api' for x in rig.log), rig.log)

    async def test_a_file_at_the_cap_is_still_uploaded(self):
        rig = Rig(self.scope, uid='owner', admin=True, size=50 * 1024 * 1024)
        await rig.call('upload_media')
        self.assertTrue(any(x[:2] == ('file', 'read') for x in rig.log), rig.log)
        self.assertIn('upload_media', [x[1] for x in rig.log if x[0] == 'api'])

    async def test_a_missing_file_is_a_home_assistant_error_not_a_traceback(self):
        rig = Rig(self.scope, uid='owner', admin=True, exists=False)
        with self.assertRaises(HomeAssistantError) as ctx:
            await rig.call('upload_media')
        self.assertIn('File not found', str(ctx.exception))
        self.assertFalse(any(x[:2] == ('file', 'read') for x in rig.log))
        self.assertFalse(any(x[0] == 'api' for x in rig.log), rig.log)

    async def test_an_unreadable_file_is_a_home_assistant_error_not_a_traceback(self):
        rig = Rig(self.scope, uid='owner', admin=True, read_error=PermissionError(13, 'Permission denied'))
        with self.assertRaises(HomeAssistantError) as ctx:
            await rig.call('upload_media')
        self.assertIn('Could not read', str(ctx.exception))
        self.assertIn('Permission denied', str(ctx.exception))
        self.assertFalse(any(x[0] == 'api' for x in rig.log), rig.log)



def add_case(service, scenario, kwargs, denied):
    async def test(self):
        rig = Rig(self.scope, **kwargs)
        if denied:
            with self.assertRaises(denied): await rig.call(service, 'frame_b' if scenario == 'wrong_frame' else None)
            self.assertEqual(rig.effects(), [], rig.log)
        else:
            await rig.call(service)
            calls = [x[1] for x in rig.log if x[0] == 'api']
            self.assertIn(EXPECTED_METHODS[service], calls)
            # Every frame-scoped call must target frame_a. The account-wide
            # palette lookup (create_list's colour) takes no frame argument;
            # exclude it by NAME — filtering on positional args would also skip
            # keyword-only calls such as upload_media and disable its check.
            for effect in (x for x in rig.log if x[0] == 'api' and x[1] not in ('get_colors', 'get_frames')):
                if service == 'upload_media':
                    self.assertEqual(effect[3]['frame_ids'], ['frame_a'])
                else:
                    self.assertEqual(effect[2][0], 'frame_a')
            self.assertEqual(sum(x[0] == 'refresh' for x in rig.log), 1)
            if kwargs.get('uid', 'reader') is None:
                self.assertFalse(any(x[0] in {'user', 'permission'} for x in rig.log))
            else:
                self.assertEqual(rig.log[0][0], 'user')
                if service not in ('upload_media', 'delete_photo'):
                    self.assertEqual(rig.log[1], ('permission','calendar.a','control'))
                    self.assertEqual(rig.registry_queries, [('calendar','skylight','skylight_frame_a_calendar')])
                else:
                    # Admin-only surfaces: no calendar-entity check is made.
                    self.assertFalse(any(x[0] == 'permission' for x in rig.log))
                    if service == 'upload_media':
                        self.assertTrue(any(x[:2] == ('file','read') for x in rig.log), rig.log)
        if scenario == 'missing_registry':
            self.assertEqual(rig.registry_queries, [('calendar','skylight','skylight_frame_a_calendar')])
    test.__name__ = f'test_{service}_{scenario}'
    setattr(RegistrationTests, test.__name__, test)

for service in EXPECTED_METHODS:
    for scenario, kwargs, denied in [
        ('unknown_user', {'uid':'unknown'}, UnknownUser),
        ('inactive_user', {'active':False, 'admin':True, 'allowed':['calendar.a']}, Unauthorized),
        ('readonly_user', {}, Unauthorized),
        ('trusted_automation', {'uid':None}, None),
    ]: add_case(service, scenario, kwargs, denied)
    if service in ('upload_media', 'delete_photo'):
        # Admin-only, like media upload: calendar control is not enough.
        add_case(service, 'control_without_admin', {'allowed':['calendar.a']}, Unauthorized)
        add_case(service, 'owner_admin', {'uid':'owner', 'admin':True}, None)
    else:
        for scenario, kwargs, denied in [
            ('correct_frame', {'allowed':['calendar.a']}, None),
            ('wrong_frame', {'allowed':['calendar.a'], 'two_frames':True}, Unauthorized),
            ('missing_registry', {'allowed':['calendar.a'], 'registry':False}, Unauthorized),
        ]: add_case(service, scenario, kwargs, denied)

if __name__ == '__main__': unittest.main(verbosity=2)
