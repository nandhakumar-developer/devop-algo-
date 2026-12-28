"""Master-contract checks shared by template deployment and child startup."""


def template_instrument(template, symbol, exchange, facts):
    from database.token_db_enhanced import get_symbol_info
    from openscript_host.template_targets import TargetCoordinator

    instrument = dict(facts.get("instrument") or {})
    contract = get_symbol_info(symbol, exchange)
    if contract and contract.contract_value:
        instrument["pointValue"] = float(contract.contract_value)
    TargetCoordinator(template, instrument)
    return {**facts, "instrument": instrument}
