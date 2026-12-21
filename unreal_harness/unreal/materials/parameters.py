"""Material parameters and the rules for using Unreal inspection results."""

PARAMETER_KINDS = ('scalar', 'vector', 'static_switch')
_BASE_PARAMETERS = (
    ('scalar', 'Metallic', 'metallic', 0.0, ('Metallic', 'металлик', 'металличность')),
    ('scalar', 'Roughness', 'roughness', 0.5, ('Roughness', 'шероховатость')),
    ('vector', 'BaseColor', 'base_color', (0.18, 0.2, 0.22, 1.0), ('BaseColor', 'RGBA', 'base_color', 'цвет')),
)
_FIELD_ALIASES = {field: aliases for _, _, field, _, aliases in _BASE_PARAMETERS}
MATERIAL_FIELDS = {field: _FIELD_ALIASES[field] for field in ('base_color', 'metallic', 'roughness')}


def base_parameters(arguments):
    """Translate material creation arguments to observable parameter values."""
    groups = {}
    for kind, name, field, default, _ in _BASE_PARAMETERS:
        value = arguments.get(field, list(default) if isinstance(default, tuple) else default)
        groups.setdefault(kind, {})[name] = value
    return groups


def parameter_field(kind):
    return kind + '_parameters'


def parameter_values(groups):
    """Yield the values requested by the caller within the supported parameter kinds."""
    for kind in PARAMETER_KINDS:
        for name, value in groups.get(kind, {}).items():
            yield kind, name, value


def observed_parameters(inspection, kind):
    return {entry['name']: entry.get('value') for entry in inspection.get(parameter_field(kind), [])}


def instance_accepts_parameters(inspection, requested):
    """Fast editing requires an instance and existing parameters of the right kinds."""
    if inspection.get('class') != '/Script/Engine.MaterialInstanceConstant':
        return False
    for kind in PARAMETER_KINDS:
        known = {entry['name'] for entry in inspection.get(parameter_field(kind), [])}
        if not set(requested.get(kind, {})) <= known:
            return False
    return True


def destination_available(inventory, path):
    """Only a complete inventory can establish absence of the material package."""
    return not inventory.get('truncated') and all(
        str(asset).split('.')[0] != path for asset in inventory.get('assets', [])
    )
