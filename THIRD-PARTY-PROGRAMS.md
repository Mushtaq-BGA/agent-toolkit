# Third-Party Programs

Intel® Agent Toolkit is licensed under the Apache License 2.0. See [LICENSE](LICENSE).

## Third-party files in this repository

| Files | Origin | License |
|---|---|---|
| `docker/chat-templates/tool_chat_template_hermes.jinja`<br>`docker/chat-templates/tool_chat_template_qwen3coder.jinja`<br>`docker/chat-templates/tool_chat_template_gemma4.jinja` | [vLLM](https://github.com/vllm-project/vllm), `examples/` directory, v0.28.0 | Apache License 2.0 |

Copyright contributors to the vLLM project. These files are included unmodified under the Apache License 2.0. A copy of the license is in [LICENSE](LICENSE).

## Third-party software installed by this toolkit

The toolkit does not include third-party binaries, container images, Helm charts or AI models. When you deploy it, it downloads them from their publishers onto your system. Each one is provided under its own license, and by deploying it you accept that license. Most are under permissive open-source licenses. Some have other terms:

| Software | License |
|---|---|
| Redis Stack server | RSALv2 or SSPL-1.0 |
| MinIO (optional, Docker Compose deployment) | AGPL-3.0 |
| LiteLLM, Langfuse | MIT, except their enterprise directories, which are under commercial licenses |
| Llama 3.1 and 3.2 models (optional) | Llama 3.1 / 3.2 Community License |
| NVIDIA Nemotron models (optional) | NVIDIA Open Model License |

Check the license of each component and model before you deploy it.
