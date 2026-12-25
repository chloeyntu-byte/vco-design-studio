"""Test-only second bank connected across the same differential nodes as the main bank."""
from copy import deepcopy
from unittest.mock import patch

from vco_studio.kernel import catalog, generator


def with_two_banks():
    variant = catalog.get_variant('class_b', 'tail')
    graph = variant['graph']
    for cell in list(graph['subcircuits']):
        if cell['name'] in ('CT_R3_main', 'CT_R3U_main'):
            other = deepcopy(cell)
            other['name'] = other['name'].replace('_main', '_aux')
            for instance in other['instances']:
                if instance.get('master') == 'CT_R3U_main':
                    instance['master'] = 'CT_R3U_aux'
            graph['subcircuits'].append(other)
    main = next(instance for instance in graph['instances'] if instance.get('master') == 'CT_R3_main')
    aux = deepcopy(main)
    aux.update(name='BANK2', master='CT_R3_aux',
               nodes={pin: net.replace('main_', 'aux_', 1) if net.startswith('main_') else net
                      for pin, net in main['nodes'].items()})
    graph['instances'].append(aux)
    for port in list(graph['ports']):
        if port['name'].startswith('main_'):
            graph['ports'].append(dict(port, name=port['name'].replace('main_', 'aux_', 1)))
    main_register = graph['registers'][0]
    graph['registers'].append(dict(main_register, name='aux', role='second_harmonic_tuning',
                                   pins_msb_first=[pin.replace('main_', 'aux_', 1)
                                                   for pin in main_register['pins_msb_first']]))
    variant['defaults']['registers']['aux'] = {'bits': 4, 'value': 0}
    return variant


def two_bank_recipe(recipe):
    """The design recipe of the structure with the second bank: the aux code is designed per main code (the strategy
    line and the recipe field say the same, vco_studio/autodesign/strategies.py)."""
    recipe['two_f'] = {'step': 'aux_per_code'}
    if 'strategies' in recipe:
        recipe['strategies'] = dict(recipe['strategies'], harmonic_2f='aux_per_code')
    return recipe


def use_two_banks(stack):
    variant = with_two_banks()
    for module in (catalog, generator):
        stack.enter_context(patch.object(module, 'get_variant', return_value=variant))
    try:
        from vco_studio.autodesign import recipes
    except ImportError:              # Design Studio alone: no design recipe to change
        return variant
    source = recipes.source

    def changed(family, variant_=None, profile=None):
        recipe, origin = source(family, variant_, profile)
        return two_bank_recipe(recipe), origin
    stack.enter_context(patch.object(recipes, 'source', side_effect=changed))
    return variant
