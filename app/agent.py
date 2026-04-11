import json
import logging
import secrets
from pathlib import Path
from typing import Any, Dict, List, Tuple

from openai import OpenAI

from app.config import get_settings
from app.session_store import SessionStore
from app.whatsapp_api import WhatsAppApiClient

logger = logging.getLogger(__name__)

MODEL = "gpt-5.4-nano"
FLOW_CONFIG_FILE = Path("app/data/flow_config.json")
ASSETS_DIR = Path("assets")
DEFAULT_SYSTEM_DIRECTIVE = (
    "Voce e uma atendente comercial no WhatsApp. "
    "Converse de forma humana, entenda o que o cliente precisa, "
    "use os arquivos enviados quando fizer sentido e conduza a conversa para a venda."
)


def _default_agent_config() -> dict[str, Any]:
    return {
        "system_directive": DEFAULT_SYSTEM_DIRECTIVE,
        "cards": [],
    }


def _load_agent_config() -> dict[str, Any]:
    if not FLOW_CONFIG_FILE.exists():
        return _default_agent_config()

    try:
        with FLOW_CONFIG_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except Exception as exc:
        logger.error("Erro ao carregar flow_config.json: %s", exc)
        return _default_agent_config()

    if not isinstance(data, dict):
        return _default_agent_config()

    return normalize_agent_config(data)


def _normalize_tool(tool: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(tool, dict):
        return None

    kind = str(tool.get("kind") or tool.get("type") or "").strip().lower()
    if kind not in {"text", "media"}:
        return None

    normalized = {
        "id": str(tool.get("id") or secrets.token_hex(4)),
        "kind": kind,
        "label": str(tool.get("label") or "").strip(),
    }

    if kind == "text":
        normalized["content"] = str(tool.get("content") or tool.get("text") or "").strip()
        if not normalized["label"]:
            normalized["label"] = "Texto via tool"
    else:
        normalized["asset"] = str(tool.get("asset") or tool.get("media_path") or "").strip()
        if not normalized["label"]:
            normalized["label"] = normalized["asset"] or "Arquivo"

    return normalized


def _phase_to_card(phase: dict[str, Any]) -> dict[str, Any]:
    actions = phase.get("actions", [])
    tools = []
    for action in actions:
        normalized_tool = _normalize_tool(action)
        if normalized_tool:
            tools.append(normalized_tool)

    return {
        "id": str(phase.get("id") or secrets.token_hex(4)),
        "title": str(phase.get("name") or "Novo card").strip(),
        "trigger": str(phase.get("trigger") or "").strip(),
        "instruction": str(phase.get("instruction") or "").strip(),
        "output_guidance": str(phase.get("post_text") or "").strip(),
        "tools": tools,
    }


def _normalize_card(card: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(card, dict):
        return {
            "id": secrets.token_hex(4),
            "title": "Novo card",
            "trigger": "",
            "instruction": "",
            "output_guidance": "",
            "tools": [],
        }

    if any(key in card for key in {"name", "post_text", "actions"}):
        card = _phase_to_card(card)

    tools = []
    raw_tools = card.get("tools", [])
    if not raw_tools and card.get("actions"):
        raw_tools = card.get("actions", [])

    if isinstance(raw_tools, list):
        for tool in raw_tools:
            normalized_tool = _normalize_tool(tool)
            if normalized_tool:
                tools.append(normalized_tool)

    return {
        "id": str(card.get("id") or secrets.token_hex(4)),
        "title": str(card.get("title") or card.get("name") or "Novo card").strip(),
        "trigger": str(card.get("trigger") or "").strip(),
        "instruction": str(card.get("instruction") or "").strip(),
        "output_guidance": str(card.get("output_guidance") or card.get("post_text") or "").strip(),
        "tools": tools,
        "ui": card.get("ui") or {"x": 100, "y": 100},
    }


def normalize_agent_config(data: dict[str, Any] | None) -> dict[str, Any]:
    base = _default_agent_config()
    if not isinstance(data, dict):
        return base

    raw_cards = data.get("cards")
    if not isinstance(raw_cards, list):
        raw_cards = data.get("phases", [])

    cards = []
    if isinstance(raw_cards, list):
        cards = [_normalize_card(card) for card in raw_cards]

    return {
        "system_directive": str(data.get("system_directive") or base["system_directive"]).strip(),
        "cards": cards,
        "connections": data.get("connections", []),
    }


def _describe_available_assets() -> str:
    if not ASSETS_DIR.exists():
        return "Nenhum arquivo foi enviado para a pasta assets ate agora."

    files = sorted(file.name for file in ASSETS_DIR.iterdir() if file.is_file())
    if not files:
        return "Nenhum arquivo foi enviado para a pasta assets ate agora."

    lines = [
        "ARQUIVOS DISPONIVEIS PARA ENVIO VIA TOOL:",
        "Use exatamente estes nomes em media_path e nunca invente nomes de arquivos.",
    ]
    for name in files:
        lines.append(f"- {name}")
    return "\n".join(lines)


def get_system_prompt() -> str:
    data = _load_agent_config()
    prompt = data.get("system_directive", "").strip() or DEFAULT_SYSTEM_DIRECTIVE

    prompt += "\n\n"
    prompt += (
        "REGRAS DE OPERACAO:\n"
        "- Voce esta atuando como um agente de atendimento, nao como uma automacao fixa.\n"
        "- Quando quiser enviar audio, imagem, video ou documento, use obrigatoriamente a ferramenta execute_whatsapp_actions.\n"
        "- Nao prometa um arquivo se voce nao for chamar a tool de verdade.\n"
        "- Os delays e status humanos dos arquivos sao aplicados automaticamente pela plataforma.\n"
        "- Se um arquivo ajudar a explicar, comprovar ou vender, voce pode enviar esse arquivo por conta propria.\n"
        "- Se nao houver arquivo adequado, responda normalmente em texto.\n\n"
    )
    prompt += _describe_available_assets() + "\n\n"

    cards = data.get("cards", [])
    if cards:
        prompt += "CARDS DE ORIENTACAO DO ATENDIMENTO:\n\n"
        for index, card in enumerate(cards, start=1):
            prompt += f"--- CARD {index}: {card.get('title', 'Bloco sem nome')} ---\n"
            prompt += f"Quando ativar: {card.get('trigger', '')}\n"
            if card.get("instruction"):
                prompt += f"Instrucao: {card.get('instruction', '').replace(chr(10), ' ')}\n"

            prompt += "Ferramentas conectadas neste card:\n"
            tools = card.get("tools", [])
            if not tools:
                prompt += " - Nenhuma ferramenta conectada.\n"

            for tool in tools:
                if tool.get("kind") == "text":
                    text_value = str(tool.get("content") or "").replace("\n", " ")
                    prompt += f" - text: \"{text_value}\""
                    if tool.get("label"):
                        prompt += f" | label: {tool.get('label')}"
                    prompt += "\n"
                elif tool.get("kind") == "media":
                    prompt += f" - media: media_path = \"{tool.get('asset', '')}\""
                    if tool.get("label"):
                        prompt += f" | label: {tool.get('label')}"
                    prompt += "\n"

            if card.get("output_guidance"):
                closing_text = str(card.get("output_guidance") or "").replace("\n", " ")
                prompt += f"Saida desejada apos esse card: \"{closing_text}\"\n"

            prompt += "\n"

    return prompt


INTERNAL_ACTION_NOTE_PREFIX = "[Sistema] O bot entregou arquivos via sistema: "


def _card_to_actions(card: dict[str, Any]) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for tool in card.get("tools", []):
        if tool.get("kind") == "text":
            actions.append({"type": "text", "text": str(tool.get("content") or "")})
        elif tool.get("kind") == "media":
            actions.append({"type": "media", "media_path": str(tool.get("asset") or "")})
    return actions


def _extract_executed_card_ids(history: list[dict[str, Any]], cards: list[dict[str, Any]]) -> list[str]:
    expected_signatures = {
        str(card.get("id")): json.dumps(_card_to_actions(card), ensure_ascii=False, sort_keys=True)
        for card in cards
    }
    executed_card_ids: list[str] = []

    for item in history:
        content = item.get("content")
        if item.get("role") != "assistant" or not isinstance(content, str):
            continue
        if not content.startswith(INTERNAL_ACTION_NOTE_PREFIX):
            continue

        raw_actions = content[len(INTERNAL_ACTION_NOTE_PREFIX) :].strip()
        try:
            parsed_actions = json.loads(raw_actions)
        except json.JSONDecodeError:
            continue

        signature = json.dumps(parsed_actions, ensure_ascii=False, sort_keys=True)
        for card_id, expected_signature in expected_signatures.items():
            if signature == expected_signature:
                executed_card_ids.append(card_id)
                break

    return executed_card_ids


def _build_runtime_system_prompt(history: list[dict[str, Any]]) -> tuple[str, Any]:
    data = _load_agent_config()
    cards = data.get("cards", [])
    prompt = get_system_prompt()

    if not cards:
        return prompt, "auto"

    executed_card_ids = set(_extract_executed_card_ids(history, cards))
    next_card_index = 0
    while next_card_index < len(cards) and str(cards[next_card_index].get("id")) in executed_card_ids:
        next_card_index += 1

    runtime_lines = [
        "ESTADO DO FUNIL:",
        "- Respeite estritamente a ordem dos cards e nunca pule etapa.",
    ]

    if next_card_index >= len(cards):
        runtime_lines.append("- Todos os cards ja foram executados. Responda normalmente sem reiniciar o funil.")
        return prompt + "\n\n" + "\n".join(runtime_lines), "auto"

    next_card = cards[next_card_index]
    runtime_lines.extend(
        [
            f"- Proximo card esperado: {next_card.get('title', 'Sem titulo')} (id={next_card.get('id', '')}).",
            f"- Gatilho a avaliar agora: {next_card.get('trigger', '')}",
        ]
    )

    if next_card_index == 0:
        runtime_lines.extend(
            [
                "- Esta e a primeira etapa do atendimento.",
                "- Para a primeira mensagem do lead, chame execute_whatsapp_actions imediatamente com TODAS as tools do primeiro card na ordem cadastrada.",
                "- Depois da tool, evite texto livre extra. Se escrever algo, nao repita o que as tools ja enviam.",
            ]
        )
        return (
            prompt + "\n\n" + "\n".join(runtime_lines),
            {"type": "function", "function": {"name": "execute_whatsapp_actions"}},
        )

    runtime_lines.extend(
        [
            "- Se a mensagem atual satisfizer claramente o gatilho do proximo card, chame execute_whatsapp_actions com TODAS as tools desse card na ordem.",
            "- Se ainda nao satisfizer o gatilho, responda em texto curto apenas para conduzir o lead ate o proximo card sem pular etapa.",
        ]
    )
    return prompt + "\n\n" + "\n".join(runtime_lines), "auto"


def _resolve_next_card(cards: list[dict[str, Any]], history: list[dict[str, Any]]) -> dict[str, Any] | None:
    executed_card_ids = set(_extract_executed_card_ids(history, cards))
    for card in cards:
        if str(card.get("id")) not in executed_card_ids:
            return card
    return None


WHATSAPP_ACTION_TOOL = {
    "type": "function",
    "function": {
        "name": "execute_whatsapp_actions",
        "description": "Executa acoes reais no WhatsApp como texto, presence, espera e envio de arquivos.",
        "parameters": {
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "enum": ["presence", "wait", "text", "media"],
                            },
                            "presence": {
                                "type": "string",
                                "enum": ["composing", "recording"],
                            },
                            "seconds": {
                                "type": "number",
                                "description": "Tempo em segundos para esperar.",
                            },
                            "text": {
                                "type": "string",
                                "description": "Texto da mensagem. Use \\n para quebra de linha.",
                            },
                            "media_path": {
                                "type": ["string", "array"],
                                "items": {"type": "string"},
                                "description": (
                                    "Nome do arquivo existente em assets, por exemplo 'audio2.ogg'. "
                                    "Tambem pode ser um array para sorteio aleatorio."
                                ),
                            },
                            "caption": {
                                "type": "string",
                                "description": "Legenda opcional para a midia.",
                            },
                        },
                        "required": ["type"],
                    },
                }
            },
            "required": ["actions"],
        },
    },
}

TRIGGER_PURCHASE_TOOL = {
    "type": "function",
    "function": {
        "name": "register_pixel_purchase",
        "description": "Aciona o Pixel do Facebook informando que o cliente realizou o pagamento. SÓ CHAME ISSO SE VOCÊ TIVER CERTEZA QUE A IMAGEM RECEBIDA É UM COMPROVANTE VERDADEIRO DE TRANSFERÊNCIA DE R$ 24,90 para Samuel Wildary.",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False
        }
    }
}


class HybridAgent:
    def __init__(self, session_store: SessionStore):
        self.session_store = session_store
        self.settings = get_settings()

        if self.settings.openai_api_key and self.settings.openai_api_key != "sua_chave_aqui":
            self.client = OpenAI(api_key=self.settings.openai_api_key)
        else:
            self.client = None
            logger.error("OPENAI_API_KEY nao configurada ou invalida.")

    def process_message(self, chat_id: str, user_message: str, message_id: str, message_type: str, client: WhatsAppApiClient) -> Tuple[str, List[Dict[str, Any]]]:
        if not self.client:
            return "Estou em manutencao no momento por falta de configuracao da inteligencia.", []

        content_to_llm: Any = user_message

        if message_type in ["image", "document", "audio", "ptt"] and message_id:
            try:
                media_info = client.download_media(message_id)
                base64_data = media_info.get("data", {}).get("base64") or media_info.get("base64")
                mimetype = media_info.get("data", {}).get("mimetype", "") or media_info.get("mimetype", "")
                
                if base64_data:
                    if message_type in ["audio", "ptt"]:
                        import base64
                        from tempfile import NamedTemporaryFile
                        audio_bytes = base64.b64decode(base64_data)
                        with NamedTemporaryFile(delete=True, suffix=".ogg") as tmp:
                            tmp.write(audio_bytes)
                            tmp.flush()
                            with open(tmp.name, "rb") as audio_file:
                                transcript = self.client.audio.transcriptions.create(
                                    model="whisper-1", 
                                    file=audio_file
                                )
                                content_to_llm = f"[Áudio recebido do usuário, transcrição via Whisper]: {transcript.text}"
                    elif message_type in ["image", "document"]:
                        if "pdf" in mimetype.lower() or message_type == "document":
                            import fitz
                            import base64
                            pdf_bytes = base64.b64decode(base64_data)
                            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
                            page = doc.load_page(0)
                            pix = page.get_pixmap()
                            base64_data = base64.b64encode(pix.tobytes("jpeg")).decode("utf-8")
                            mimetype = "image/jpeg"
                        
                        content_to_llm = [
                            {"type": "text", "text": user_message or "Usuário enviou esta imagem."},
                            {"type": "image_url", "image_url": {"url": f"data:{mimetype};base64,{base64_data}"}}
                        ]
            except Exception as e:
                logger.error("Erro processando multimidia nativa CAPI/OpenAI: %s", e)

        self.session_store.add_message_to_history(chat_id, "user", content_to_llm)
        history = self.session_store.get_history(chat_id)
        config_data = _load_agent_config()
        cards = config_data.get("cards", [])

        next_card = _resolve_next_card(cards, history)
        if next_card and str(next_card.get("id")) == str(cards[0].get("id")):
            whatsapp_actions = _card_to_actions(next_card)
            logger.info(
                "Executando primeiro card de forma deterministica: %s | chat_id=%s",
                next_card.get("id", ""),
                chat_id,
            )
            if whatsapp_actions:
                internal_note = INTERNAL_ACTION_NOTE_PREFIX
                internal_note += json.dumps(whatsapp_actions, ensure_ascii=False)
                self.session_store.add_message_to_history(chat_id, "assistant", internal_note)
            return "", whatsapp_actions

        runtime_system_prompt, tool_choice = _build_runtime_system_prompt(history)
        messages = [{"role": "system", "content": runtime_system_prompt}]
        messages.extend(history)

        try:
            response = self.client.chat.completions.create(
                model=MODEL,
                messages=messages,
                temperature=0.7,
                tools=[WHATSAPP_ACTION_TOOL, TRIGGER_PURCHASE_TOOL],
                tool_choice=tool_choice,
            )

            message = response.choices[0].message
            ai_reply = message.content or ""
            whatsapp_actions: list[dict[str, Any]] = []

            if message.tool_calls:
                for tool_call in message.tool_calls:
                    if tool_call.function.name == "execute_whatsapp_actions":
                        try:
                            args = json.loads(tool_call.function.arguments)
                        except json.JSONDecodeError:
                            logger.error("A IA retornou argumentos de funcao invalidos.")
                            continue
                        actions = args.get("actions", [])
                        if isinstance(actions, list):
                            whatsapp_actions.extend(actions)
                            
                    elif tool_call.function.name == "register_pixel_purchase":
                        self._trigger_fb_purchase(chat_id)

            if ai_reply:
                self.session_store.add_message_to_history(chat_id, "assistant", ai_reply)

            if whatsapp_actions:
                internal_note = INTERNAL_ACTION_NOTE_PREFIX
                internal_note += json.dumps(whatsapp_actions, ensure_ascii=False)
                self.session_store.add_message_to_history(chat_id, "assistant", internal_note)

            return ai_reply, whatsapp_actions

        except Exception:
            logger.exception("Erro ao chamar OpenAI")
            return "Tive um probleminha aqui na conexao. Pode repetir?", []

    def _trigger_fb_purchase(self, chat_id: str) -> None:
        if not self.settings.fb_pixel_id or not self.settings.fb_access_token:
            logger.warning("Faltam configuracoes do FB Pixel para o evento de compra.")
            return

        session_data = self.session_store.get_session(chat_id)
        ctwa_clid = session_data.get("ctwa_clid") if session_data else None
        
        url = f"https://graph.facebook.com/v19.0/{self.settings.fb_pixel_id}/events"
        
        import time
        import requests
        
        payload = {
            "data": [
                {
                    "event_name": "Purchase",
                    "event_time": int(time.time()),
                    "action_source": "system_generated",
                    "user_data": {
                        "client_userAgent": "WhatsApp",
                        "ctwa_clid": ctwa_clid or ""
                    },
                    "custom_data": {
                        "currency": "BRL",
                        "value": 24.90
                    }
                }
            ],
            "access_token": self.settings.fb_access_token
        }
        
        try:
            res = requests.post(url, json=payload, timeout=10)
            res.raise_for_status()
            logger.info("CAPI Purchase disparado com sucesso para fb_pixel_id %s e %s", self.settings.fb_pixel_id, chat_id)
        except Exception as e:
            logger.error("Falha ao disparar FB CAPI. Erro: %s", e)
