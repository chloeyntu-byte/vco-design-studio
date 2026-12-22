"""JSON-schema subset check without third-party packages (from public DS ``vco_studio/schemacheck.py``): type, const,
enum, required, properties, additionalProperties, patternProperties, items, minItems / maxItems, minimum / maximum,
oneOf / anyOf and local ``$ref`` (#/definitions/... or #/$defs/...)."""
import re


def _type_ok(v, kind):
    for k in (kind if isinstance(kind, list) else [kind]):
        if (k == 'object' and isinstance(v, dict)) or (k == 'array' and isinstance(v, list)) \
                or (k == 'string' and isinstance(v, str)) or (k == 'boolean' and isinstance(v, bool)) \
                or (k == 'null' and v is None) or (k == 'integer' and isinstance(v, int) and not isinstance(v, bool)) \
                or (k == 'number' and isinstance(v, (int, float)) and not isinstance(v, bool)):
            return True
    return False


def _resolve(ref, root):
    if not ref.startswith('#/'):
        raise ValueError('only local $ref supported: %s' % ref)
    node = root
    for part in ref[2:].split('/'):
        node = node[part]
    return node


def _check(doc, sch, root, path):
    if sch is True or sch == {}:
        return []
    if sch is False:
        return ['%s: not allowed' % path]
    if '$ref' in sch:
        return _check(doc, _resolve(sch['$ref'], root), root, path)
    errs = []
    if 'type' in sch and not _type_ok(doc, sch['type']):
        return ['%s: expected %s, got %s' % (path, sch['type'], type(doc).__name__)]
    if 'const' in sch and doc != sch['const']:
        errs.append('%s: expected %r' % (path, sch['const']))
    if 'enum' in sch and doc not in sch['enum']:
        errs.append('%s: %r not in %s' % (path, doc, sch['enum']))
    for key in ('oneOf', 'anyOf'):
        if key in sch:
            ok = [s for s in sch[key] if not _check(doc, s, root, path)]
            if (key == 'oneOf' and len(ok) != 1) or (key == 'anyOf' and not ok):
                errs.append('%s: %d of the %s alternatives match' % (path, len(ok), key))
    if isinstance(doc, (int, float)) and not isinstance(doc, bool):
        if 'minimum' in sch and doc < sch['minimum']:
            errs.append('%s: %s < minimum %s' % (path, doc, sch['minimum']))
        if 'maximum' in sch and doc > sch['maximum']:
            errs.append('%s: %s > maximum %s' % (path, doc, sch['maximum']))
    if isinstance(doc, dict):
        for k in sch.get('required', []):
            if k not in doc:
                errs.append('%s: missing %s' % (path, k))
        props = sch.get('properties') or {}
        pats = sch.get('patternProperties') or {}
        for k, v in doc.items():
            p = '%s.%s' % (path, k)
            if k in props:
                errs += _check(v, props[k], root, p)
                continue
            hit = [s for rx, s in pats.items() if re.search(rx, k)]
            for s in hit:
                errs += _check(v, s, root, p)
            if not hit and 'additionalProperties' in sch:
                errs += _check(v, sch['additionalProperties'], root, p)
    if isinstance(doc, list):
        if 'minItems' in sch and len(doc) < sch['minItems']:
            errs.append('%s: fewer than %d items' % (path, sch['minItems']))
        if 'maxItems' in sch and len(doc) > sch['maxItems']:
            errs.append('%s: more than %d items' % (path, sch['maxItems']))
        if isinstance(sch.get('items'), dict):
            for i, x in enumerate(doc):
                errs += _check(x, sch['items'], root, '%s[%d]' % (path, i))
        elif isinstance(sch.get('items'), list):
            for i, (x, s) in enumerate(zip(doc, sch['items'])):
                errs += _check(x, s, root, '%s[%d]' % (path, i))
    return errs


def check(doc, schema):
    """List of errors ([] = valid) of ``doc`` against the schema dict ``schema``."""
    return _check(doc, schema, schema, '$')
