# Append to sitecustomize.py (after imports / _emit exist):
try:
    import forward_activation_prometheus as _viknow_forward_act

    _viknow_forward_act.install()
except Exception as _viknow_forward_act_exc:  # noqa: BLE001
    _emit(f"forward_activation_prometheus: {_viknow_forward_act_exc}")