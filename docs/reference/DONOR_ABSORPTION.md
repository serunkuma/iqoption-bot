# Donor Absorption Record

Status: Historical

> The Data Engine and both signal engines were absorbed once from the
> donor project at a pinned commit and are now ordinary IQ-owned code.
> This record is provenance, not a sync contract. The donor is no longer
> imported, synced, or tracked at runtime.

---

## Source

- Donor checkout: `C:\Users\sirer\Documents\GitHub\pocket-auto-v3`
- Donor commit: `c53f2cbdd588f464ee9cf57cba7c7f419ee177d1`
- Donor message: `does reserch and cycle-driven model`
- Absorption date: 2026-12-14

## Namespace rewrites applied once

| Donor import | Repository import |
|---|---|
| `core.contracts` | `engines.contracts` |
| `utils.time_provider` | `engines.utils.time_provider` |
| `engines.data.*`, `engines.events.*`, `engines.risk.*`, `engines.signal.*` | unchanged |

## Absorbed files

The written hash is the file as absorbed. Later edits are ordinary owned-code
changes and are not expected to match this table.

| Donor path | Repository path | Donor sha256 | Written sha256 |
|---|---|---|---|
| `core/contracts.py` | `engines/contracts.py` | `07e2deb7ab0a6871378c5944529f5740858a5d5f4967ad7145204b802e24ee14` | `1d19d41c654102ac358326e8ce8ce69b89cdf0a4736108db88a05d115d3eaf38` |
| `utils/time_provider.py` | `engines/utils/time_provider.py` | `ae382b2272e5ad695f619630df2c006a8dc9a9e2dbf86f90547c145b675bab0d` | `8e029e78c6d5c7cd5e6fdad89a36bfe2a58de3c9aa49fe34d7636dc946b5faa1` |
| `engines/data/candles.py` | `engines/data/candles.py` | `15bccbc2fab4c3d3efd7e6eab654a04aecac0f229251acfb97fcf6df568fedde` | `15bccbc2fab4c3d3efd7e6eab654a04aecac0f229251acfb97fcf6df568fedde` |
| `engines/data/engine.py` | `engines/data/engine.py` | `a9289d4a03cc0cb745cc783f33c080f4b5522b24e450f5233ce275631c37486c` | `a9289d4a03cc0cb745cc783f33c080f4b5522b24e450f5233ce275631c37486c` |
| `engines/data/feature_builder.py` | `engines/data/feature_builder.py` | `0946adb5f9d387c85722c7ba6934662bbeb34cd2fab9fb8c718f3833aaf792ea` | `0946adb5f9d387c85722c7ba6934662bbeb34cd2fab9fb8c718f3833aaf792ea` |
| `engines/data/history.py` | `engines/data/history.py` | `b180af23810ba9f4ef8ca809256932c1b03fd927a3b5940fefb250ddfb7921f0` | `b180af23810ba9f4ef8ca809256932c1b03fd927a3b5940fefb250ddfb7921f0` |
| `engines/data/hour_auction.py` | `engines/data/hour_auction.py` | `ccb2f6a7a951af2ddc8724385f1f1ac81c43980401bfdd3c194749fc4e9e9280` | `ccb2f6a7a951af2ddc8724385f1f1ac81c43980401bfdd3c194749fc4e9e9280` |
| `engines/data/macro_memory.py` | `engines/data/macro_memory.py` | `400e6be2ff9bb43f75ff290e81393550f7c4eea09dbe37e34cf33545ff8d84cc` | `400e6be2ff9bb43f75ff290e81393550f7c4eea09dbe37e34cf33545ff8d84cc` |
| `engines/data/physics.py` | `engines/data/physics.py` | `e845a411cb23c8e49327a44e1091f4b97c6fe98e989e7677e60d0405e88683b3` | `e845a411cb23c8e49327a44e1091f4b97c6fe98e989e7677e60d0405e88683b3` |
| `engines/data/shared_features.py` | `engines/data/shared_features.py` | `d688b3c193e79aeda89198055682564909bcfcbf1aca4ee29e2ecf0d57490acd` | `d688b3c193e79aeda89198055682564909bcfcbf1aca4ee29e2ecf0d57490acd` |
| `engines/data/snapshot.py` | `engines/data/snapshot.py` | `927eea5b1ae712eeefa745643e925d6a9a7c7e9785d41f9a4989e3ec3b0f54ed` | `927eea5b1ae712eeefa745643e925d6a9a7c7e9785d41f9a4989e3ec3b0f54ed` |
| `engines/data/structure.py` | `engines/data/structure.py` | `fd7a8d7a6584db84c9df1bd95fbd26f06aaf1a2157d702a84f9d0e12c9a0f554` | `fd7a8d7a6584db84c9df1bd95fbd26f06aaf1a2157d702a84f9d0e12c9a0f554` |
| `engines/events/bus.py` | `engines/events/bus.py` | `0fda3c31576ef03bac19d541e58603eb59b5fb0b8c8518455f189cdb94966dcb` | `0fda3c31576ef03bac19d541e58603eb59b5fb0b8c8518455f189cdb94966dcb` |
| `engines/risk/bust.py` | `engines/risk/bust.py` | `0efc1b9563dca77ac036b960ba12d24a7e0f1d906c481064b34aae6835e60cb0` | `0efc1b9563dca77ac036b960ba12d24a7e0f1d906c481064b34aae6835e60cb0` |
| `engines/signal/quality.py` | `engines/signal/quality.py` | `ec269c16ffa277d16a02537730db0c63d6f0876f0fb86259a375602765e88cf6` | `ec269c16ffa277d16a02537730db0c63d6f0876f0fb86259a375602765e88cf6` |
| `engines/signal/event_driven/__init__.py` | `engines/signal/event_driven/__init__.py` | `e40911d52f77d84b97681ababbaed4505badda77df967abe09a9df72a8fa0002` | `e40911d52f77d84b97681ababbaed4505badda77df967abe09a9df72a8fa0002` |
| `engines/signal/event_driven/cadence.py` | `engines/signal/event_driven/cadence.py` | `57d579d8a9c81fa3ff5f8ef282a32af39156bb1116d2747c5bb7774131194c9b` | `57d579d8a9c81fa3ff5f8ef282a32af39156bb1116d2747c5bb7774131194c9b` |
| `engines/signal/event_driven/calibration.json` | `engines/signal/event_driven/calibration.json` | `722bef7d44595f83f44ff2e77e8b2d403ef4df871e03421fbff679b9dab3e6b7` | `722bef7d44595f83f44ff2e77e8b2d403ef4df871e03421fbff679b9dab3e6b7` |
| `engines/signal/event_driven/calibration.py` | `engines/signal/event_driven/calibration.py` | `a8341059877ec21d1721d22d4ab5c8eab48a115b34961e49a4b59e117370a8ec` | `a8341059877ec21d1721d22d4ab5c8eab48a115b34961e49a4b59e117370a8ec` |
| `engines/signal/event_driven/chain.py` | `engines/signal/event_driven/chain.py` | `b1243de01a5a0a0febab2ee8e0695bbc3c4496e96b03fe463fbed773afbe0949` | `b1243de01a5a0a0febab2ee8e0695bbc3c4496e96b03fe463fbed773afbe0949` |
| `engines/signal/event_driven/chain_runtime.py` | `engines/signal/event_driven/chain_runtime.py` | `7d412de42ab9e6cdfef000902675bd47684bfa62d016e9817498520ceeb8d8a8` | `7d412de42ab9e6cdfef000902675bd47684bfa62d016e9817498520ceeb8d8a8` |
| `engines/signal/event_driven/contract.py` | `engines/signal/event_driven/contract.py` | `87633abf73dddf0a598aeced40fcbeefc89728d76ca542d8454a24c88d8f991a` | `87633abf73dddf0a598aeced40fcbeefc89728d76ca542d8454a24c88d8f991a` |
| `engines/signal/event_driven/cross_asset.py` | `engines/signal/event_driven/cross_asset.py` | `41b6e5de9659b14860a94a160f467c720efbdfe7510d96dfc7999bbc6778a780` | `41b6e5de9659b14860a94a160f467c720efbdfe7510d96dfc7999bbc6778a780` |
| `engines/signal/event_driven/dataset.py` | `engines/signal/event_driven/dataset.py` | `8bc04b85223577c41c15f582513d281e19a1feb5dbdfea6b5123f660da842f6a` | `8bc04b85223577c41c15f582513d281e19a1feb5dbdfea6b5123f660da842f6a` |
| `engines/signal/event_driven/decision.py` | `engines/signal/event_driven/decision.py` | `edebe4de818f7519ff8666247318e818fd4dff8f2ce51cebe58e3f2c8f403f46` | `edebe4de818f7519ff8666247318e818fd4dff8f2ce51cebe58e3f2c8f403f46` |
| `engines/signal/event_driven/event_detector.py` | `engines/signal/event_driven/event_detector.py` | `946c482ce9fbf7a9781e72025a669c938c8da3f14e4f8597623f6e17ea4d88c3` | `946c482ce9fbf7a9781e72025a669c938c8da3f14e4f8597623f6e17ea4d88c3` |
| `engines/signal/event_driven/feature_schema.py` | `engines/signal/event_driven/feature_schema.py` | `6de77475ce55979a9e8595bfc7fd911619fc3d69b0ab7769967f773f1dd1f957` | `6de77475ce55979a9e8595bfc7fd911619fc3d69b0ab7769967f773f1dd1f957` |
| `engines/signal/event_driven/features.py` | `engines/signal/event_driven/features.py` | `91731d775108356abbabfa6678440e9d07581c7ddf45bff86c8e73f8e5d13af5` | `91731d775108356abbabfa6678440e9d07581c7ddf45bff86c8e73f8e5d13af5` |
| `engines/signal/event_driven/filter_features.py` | `engines/signal/event_driven/filter_features.py` | `627fa981cc616cdb4f7f4b5ea98a8139ce241dc52f4207f72b98fb8abc50c650` | `627fa981cc616cdb4f7f4b5ea98a8139ce241dc52f4207f72b98fb8abc50c650` |
| `engines/signal/event_driven/history.py` | `engines/signal/event_driven/history.py` | `dfc7dbe845723bf3282ed025b98c22c2c11944d5b8483ee18b019b778f7b2797` | `dfc7dbe845723bf3282ed025b98c22c2c11944d5b8483ee18b019b778f7b2797` |
| `engines/signal/event_driven/inference.py` | `engines/signal/event_driven/inference.py` | `bcf64d5d4dc9fbb5fe7871426ce2a9a42f35a523bc21b3111839f3535406c991` | `bcf64d5d4dc9fbb5fe7871426ce2a9a42f35a523bc21b3111839f3535406c991` |
| `engines/signal/event_driven/labels.py` | `engines/signal/event_driven/labels.py` | `1128a23f42e2d86bbeb053c14d28c39d51bc606eb1d3d54ce596a564d3a1d012` | `1128a23f42e2d86bbeb053c14d28c39d51bc606eb1d3d54ce596a564d3a1d012` |
| `engines/signal/event_driven/ledger.py` | `engines/signal/event_driven/ledger.py` | `ac7e5872d2880d3cbfd56a579b82eb5fc72fafcbcb7afd857ea0e0343eb4a3cf` | `ac7e5872d2880d3cbfd56a579b82eb5fc72fafcbcb7afd857ea0e0343eb4a3cf` |
| `engines/signal/event_driven/location_features.py` | `engines/signal/event_driven/location_features.py` | `006e9c6d2db68d34b4bf93c88acfc135e9045c441baf03cbf18a8bc9b0164d85` | `006e9c6d2db68d34b4bf93c88acfc135e9045c441baf03cbf18a8bc9b0164d85` |
| `engines/signal/event_driven/offline_ledger.py` | `engines/signal/event_driven/offline_ledger.py` | `cde6e3214bf27d54add84cd4615ac2fde48d2fc6f1c0d5a05e4036d268ed1308` | `cde6e3214bf27d54add84cd4615ac2fde48d2fc6f1c0d5a05e4036d268ed1308` |
| `engines/signal/event_driven/package_inference.py` | `engines/signal/event_driven/package_inference.py` | `c0223a12d4802d12778cd432e4245cbb0612ae3211ebc265f426a35cae78a802` | `c0223a12d4802d12778cd432e4245cbb0612ae3211ebc265f426a35cae78a802` |
| `engines/signal/event_driven/package_training.py` | `engines/signal/event_driven/package_training.py` | `c08fcf349d2ca15e2df9adae77c3e7c8b2cec9b810fce3607fb4910d7fbed25f` | `c08fcf349d2ca15e2df9adae77c3e7c8b2cec9b810fce3607fb4910d7fbed25f` |
| `engines/signal/event_driven/regimes.py` | `engines/signal/event_driven/regimes.py` | `eacadf9b953bd8ff91ca9b4f626b186524a09b0f864e3cb9d140315758596f68` | `eacadf9b953bd8ff91ca9b4f626b186524a09b0f864e3cb9d140315758596f68` |
| `engines/signal/event_driven/replay.py` | `engines/signal/event_driven/replay.py` | `a882fb98f515066d4856f9a6ecbfd03eff092a882d19119bcc3c80fcffffeaa0` | `a882fb98f515066d4856f9a6ecbfd03eff092a882d19119bcc3c80fcffffeaa0` |
| `engines/signal/event_driven/session_eval.py` | `engines/signal/event_driven/session_eval.py` | `fe476a5ae4c3e3278dd3963cb886b27730fb308c67895bd3c346a41ac869820b` | `fe476a5ae4c3e3278dd3963cb886b27730fb308c67895bd3c346a41ac869820b` |
| `engines/signal/event_driven/snapshot.py` | `engines/signal/event_driven/snapshot.py` | `50fe5f3b02c31337bfc297ac30eb712f291c523387b0308dee08ccd6e4dea7e9` | `50fe5f3b02c31337bfc297ac30eb712f291c523387b0308dee08ccd6e4dea7e9` |
| `engines/signal/event_driven/stats.py` | `engines/signal/event_driven/stats.py` | `9deaf564b5c000c11b372363cbb5d01535df3f833f495f0f29d3b3568113b738` | `9deaf564b5c000c11b372363cbb5d01535df3f833f495f0f29d3b3568113b738` |
| `engines/signal/event_driven/structure.py` | `engines/signal/event_driven/structure.py` | `2bff86965fbb2ea0570fb2f833faa2410c217736cc23cfc36c19e334af50ee31` | `2bff86965fbb2ea0570fb2f833faa2410c217736cc23cfc36c19e334af50ee31` |
| `engines/signal/event_driven/trade_classification.py` | `engines/signal/event_driven/trade_classification.py` | `4830e9b5f69fa51091cfeb2c8dd7c3fe11ce217b1805010f420de473e297c7f1` | `4830e9b5f69fa51091cfeb2c8dd7c3fe11ce217b1805010f420de473e297c7f1` |
| `engines/signal/event_driven/training.py` | `engines/signal/event_driven/training.py` | `aa5a2a77e462bce4f2014f0afa625fe1e03766079cac00308d3c5d6cc02a8741` | `aa5a2a77e462bce4f2014f0afa625fe1e03766079cac00308d3c5d6cc02a8741` |
| `engines/signal/event_driven/trigger.py` | `engines/signal/event_driven/trigger.py` | `b8c946769cb63d1f4cb4ed338ee9d6ed216e275e893e5dd006f5546f819612ee` | `4a27329cb676bfbba6333206a57f94525554fbc408f61068d588fa44705a670d` |
| `engines/signal/cycle_driven/__init__.py` | `engines/signal/cycle_driven/__init__.py` | `45be8dd23385acfabdcdddc5c2571dd911937e594ae38df15716141c7604e735` | `45be8dd23385acfabdcdddc5c2571dd911937e594ae38df15716141c7604e735` |
| `engines/signal/cycle_driven/c8_trigger.py` | `engines/signal/cycle_driven/c8_trigger.py` | `01f02556822a7c1ec3bf1158a287c4bf6af45b6924d876b1683e64720a203a99` | `01f02556822a7c1ec3bf1158a287c4bf6af45b6924d876b1683e64720a203a99` |
| `engines/signal/cycle_driven/calibration.json` | `engines/signal/cycle_driven/calibration.json` | `25c4446b75586243bf7b3683dcdf46ba556b11cdc3ccfc65bd5e6f981113a66d` | `25c4446b75586243bf7b3683dcdf46ba556b11cdc3ccfc65bd5e6f981113a66d` |
| `engines/signal/cycle_driven/calibration.py` | `engines/signal/cycle_driven/calibration.py` | `cafd09a4d8ce72e482694c9e9048ff8829ea8f9a981a6e41ed4cea3d1ed6610a` | `cafd09a4d8ce72e482694c9e9048ff8829ea8f9a981a6e41ed4cea3d1ed6610a` |
| `engines/signal/cycle_driven/cycle.py` | `engines/signal/cycle_driven/cycle.py` | `983644fcd80714e1b25b19bee588b25c4226ac3a88546db861d8e407b396aa4e` | `983644fcd80714e1b25b19bee588b25c4226ac3a88546db861d8e407b396aa4e` |
| `engines/signal/cycle_driven/dataset.py` | `engines/signal/cycle_driven/dataset.py` | `1ea4f4fe09dd025c28690a04dc0d0239acd04dc340c28122acfa6dd961ff008e` | `1ea4f4fe09dd025c28690a04dc0d0239acd04dc340c28122acfa6dd961ff008e` |
| `engines/signal/cycle_driven/decision.py` | `engines/signal/cycle_driven/decision.py` | `2b8a67f0fe9348b81a8b3d590b399329afa53ed80c9a42dad5dd8f1afc783eb9` | `2b8a67f0fe9348b81a8b3d590b399329afa53ed80c9a42dad5dd8f1afc783eb9` |
| `engines/signal/cycle_driven/features.py` | `engines/signal/cycle_driven/features.py` | `b0bfb74aff569ae0b9c11681e2f793ad6a7bf88d7028760389ef1df7aecfe4a0` | `b0bfb74aff569ae0b9c11681e2f793ad6a7bf88d7028760389ef1df7aecfe4a0` |
| `engines/signal/cycle_driven/package_inference.py` | `engines/signal/cycle_driven/package_inference.py` | `2ae02e87a989b89e0b340370d6f1f2acf2137da98d18f4973135b81d46246e27` | `2ae02e87a989b89e0b340370d6f1f2acf2137da98d18f4973135b81d46246e27` |
| `engines/signal/cycle_driven/package_training.py` | `engines/signal/cycle_driven/package_training.py` | `ce204a56179be7b6afece8998624976168fc319bdc584ff4e1b2a14947860fa6` | `ce204a56179be7b6afece8998624976168fc319bdc584ff4e1b2a14947860fa6` |
| `engines/signal/cycle_driven/streak.py` | `engines/signal/cycle_driven/streak.py` | `eabb5240083fc9bdc480f2c2c5dd3dedb7769a0e35b29d28e3e4724e50634481` | `eabb5240083fc9bdc480f2c2c5dd3dedb7769a0e35b29d28e3e4724e50634481` |
| `engines/signal/cycle_driven/trigger.py` | `engines/signal/cycle_driven/trigger.py` | `20deafcf6168102757acaa1241281bdd9fa00ff6b371b5373ca7e32129bf93f5` | `a2dcff67732bfbee6b3a72651e829560d6b6e35223d0c2b88bcfa31573ae7e54` |

## Deliberately excluded

These donor modules were read for reference but are not part of the
absorption. Nothing here may be imported without a new decision.

| Area | Modules | Why |
|---|---|---|
| Signal arbiter and proposal models | `engines/signal/arbiter.py`, `mean_reversion/`, `continuation/`, `elite_*`, `policies/` | IQ has one direct engine at a time; the arbiter is donor-only |
| Donor orchestration | `engines/orchestration/`, `runner.py` | IQ owns its runner |
| Donor feed and capture | `engines/data/price_feed.py`, `tick_capture.py`, `broker_adapter.py`, `asset_metadata.py`, `derived.py`, `projections.py`, `redis_bridge.py`, `payout_monitor.py` | IQ owns tick ingress, history, and payout |
| Donor reporting and learning | `engines/reporting/`, `engines/learning/`, `engines/telemetry/`, `engines/selection/` | IQ owns its storage and telemetry |
| Data server and dashboard | `data-server/`, `dashboard/` | Not applicable |

## Contract

1. `engines/` is owned code. Change it here; there is no re-sync.
2. Behaviour that diverges from the donor is intentional and recorded
   in the decision log.
3. A model artifact pins the owned feature-schema version, not a donor
   commit.

