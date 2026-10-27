# Changelog

## 0.1.0 (2026-10-27)


### Features

* **fleet:** nightly hermes-autoupdate with post-update checks and a Matrix report ([795ec6d](https://github.com/HarshitRuwali/iris/commit/795ec6d3c5a780a32b49e859c744b771be97d15e))
* **hermes:** background helpers run on Haiku by default with a lean toolset list ([86c7ed4](https://github.com/HarshitRuwali/iris/commit/86c7ed4760facd211acf7dfd63a3a325fa487e73))
* **hermes:** Iris's hand-offs to Argus keep one conversation per thread ([d1f68a3](https://github.com/HarshitRuwali/iris/commit/d1f68a3de657a468aa1bed600296eb5eb98987ed))
* **hermes:** Iris's hand-offs to Argus keep one conversation per thread ([073e7e7](https://github.com/HarshitRuwali/iris/commit/073e7e7641af861e64050a51d8e3782f8796f75b))
* **hermes:** sudo approval gate for Iris (A1-T11) ([eee3be7](https://github.com/HarshitRuwali/iris/commit/eee3be7ce65154533322c518462010736cfdc1b3))
* **hermes:** T3 Code over MCP: sign-in script, renewal test and the t3-code skill ([668ce5e](https://github.com/HarshitRuwali/iris/commit/668ce5ecfcdb1b7ff9100a87821b539990382230))
* **mail:** read-only Gmail access, newsletter digest and to-do queue for Iris ([6dc7b56](https://github.com/HarshitRuwali/iris/commit/6dc7b5639d4d54052e26bdafa95f77860c23e71a))
* **voice:** "Friday" replaces "Jarvis" as the second wake word, at the start only ([d0db66c](https://github.com/HarshitRuwali/iris/commit/d0db66c5e3bba0be7e213a9097bb4d2ca08c6ada))
* **voice:** fast tier route header, Haiku lookups, follow window and a morning brief ([584b799](https://github.com/HarshitRuwali/iris/commit/584b799e7a03662673a5af89f69055578f108139))
* **voice:** faster replies: local-model answers, timers, play a song by name ([8beb960](https://github.com/HarshitRuwali/iris/commit/8beb9605ab5c484914d51625fb9d616ad1c59e64))
* **voice:** guided wake-word recording session ([c5a1553](https://github.com/HarshitRuwali/iris/commit/c5a1553128342e71efc88a9245b5c36da490549c))
* **voice:** hotword boosting for "Iris" and a keyword spotter that confirms weak wakes ([41cd654](https://github.com/HarshitRuwali/iris/commit/41cd654877c09c4588d9edffc8369136d000fc0a))
* **voice:** hybrid mode, short music commands without a wake word, Jarvis ([a6995d6](https://github.com/HarshitRuwali/iris/commit/a6995d63717bb89f8881cd1a54489758f4e495ae))
* **voice:** play music on a spotifyd speaker through Hermes's Spotify plugin ([7376e8b](https://github.com/HarshitRuwali/iris/commit/7376e8b0441f0e6ed779e3d81c84f6c12d5f3662))
* **voice:** play music on Spotify Soloist, controlled by the relay ([934107d](https://github.com/HarshitRuwali/iris/commit/934107df98ebcf61222e403d1e6952f96aef8958))
* **voice:** send requests sooner and answer simple commands locally ([7abe8da](https://github.com/HarshitRuwali/iris/commit/7abe8da9d9c037a01d09e87d59c8bdd6b19c3884))
* **voice:** speak replies while Hermes writes them, resident speech server ([5099e82](https://github.com/HarshitRuwali/iris/commit/5099e8263ecd6210cbaa1ff840f16b9f28668c10))
* **voice:** voice loop on the box: listener, Hermes relay, install ([b11a0e7](https://github.com/HarshitRuwali/iris/commit/b11a0e7210d1f3cca973474b27d93496f07f7712))
* **voice:** voice loop on the box: listener, Hermes relay, install ([9a5c194](https://github.com/HarshitRuwali/iris/commit/9a5c1949a96c4570520e596325e5393d8c76c38b))
* **voice:** wake when the name appears anywhere in the sentence ([cc1360b](https://github.com/HarshitRuwali/iris/commit/cc1360b6b6b5268a204ddc7398539c5798715967))


### Bug Fixes

* **ci:** review fixes for release versioning ([a9bd64f](https://github.com/HarshitRuwali/iris/commit/a9bd64f892e86e8fa8cdd457d8a5d28f8eb9f84e))
* **hermes:** a2a-handoff keeps one Argus conversation per desk for voice sessions ([d206100](https://github.com/HarshitRuwali/iris/commit/d206100149ab2645530bed8e8597756bc9ae530f))
* **voice:** keep the open session until it is due, add a listener smoke test ([03ead02](https://github.com/HarshitRuwali/iris/commit/03ead02c99a26e695b4f58d7ca433d0c97e6c293))
* **voice:** runs from armed-only sessions no longer hold the answer window open ([562c6fc](https://github.com/HarshitRuwali/iris/commit/562c6fc9541fd3634699fb837c23a74e5efb2a10))
* **voice:** Soloist waits for the network before logging in to Spotify ([c07b216](https://github.com/HarshitRuwali/iris/commit/c07b216ad47eb640642cef11d552b77f77790278))
* **voice:** the speech socket request accepts a Path as the output file ([d751fb9](https://github.com/HarshitRuwali/iris/commit/d751fb916d323cddb337ef7884213cc92c308223))


### Refactoring

* **repo:** name every folder for what it holds, one-way dependencies ([d0e87d6](https://github.com/HarshitRuwali/iris/commit/d0e87d63757ab0a853441d6c4ca5c6edfad23000))


### Documentation

* add the everyday skills to the tier policy and the Gochi change list ([217078f](https://github.com/HarshitRuwali/iris/commit/217078f23b7f87cc29f782af510fba40281b810d))
* correct merge method and version claims in the releasing guide ([1dfcc79](https://github.com/HarshitRuwali/iris/commit/1dfcc79f97718d2628ce3b57c5c9660a31722916))
* everyday skills in the tier policy and the Gochi change list ([0d8407c](https://github.com/HarshitRuwali/iris/commit/0d8407cbc6785a1f00a863d417728ee838ffa2d4))
* everyday skills review fixes (music path within Spotify policy, tiers, tests) ([a755a8d](https://github.com/HarshitRuwali/iris/commit/a755a8d29c214c1d6fcbcbd124d769168ea54010))
* Gochi changes Iris needs (issues are disabled on that repo) ([62c3085](https://github.com/HarshitRuwali/iris/commit/62c30859561c2f8d8d5da8bf7abc0c6006d353cd))
* releasing guide ([e56e4f3](https://github.com/HarshitRuwali/iris/commit/e56e4f3f12c24742024180e035238926f5fafa35))
* tests/foundation README (how to run the Part A checks) ([4a6c50c](https://github.com/HarshitRuwali/iris/commit/4a6c50ccf845a71dbd822f514784b6723c51e1a0))
