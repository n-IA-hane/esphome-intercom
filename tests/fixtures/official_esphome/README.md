# Micro Wake Word regression control

The installed ESPHome distribution supplies the active Micro Wake Word and
HTTP components. `mww_before_reload_fix` preserves the historical negative
control at `373224c141dceadbb67ace263040cbfc802c5968`. Eight cases should
fail with that version and all eleven should pass with the native provider.

`sources.json` records the source path, revision and SHA256 of each historical
file. `scripts/official_component_fixtures.py` verifies the files before use.
The tests observe inference input and invocation timing in feature steps.
The TensorFlow Lite and device services are test substitutes around the actual
`streaming_model.cpp` source.

ESPHome's GPLv3 license applies to these C++ files. See
`licenses/ESPHOME-LICENSE.txt`.
