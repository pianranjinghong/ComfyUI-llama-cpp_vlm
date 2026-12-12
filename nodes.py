import os
import io
import gc
import json
import base64
import random
import tempfile
import subprocess
import re
import torch
import inspect

import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import gaussian_filter
from .support.cqdm import cqdm
from .support.gguf_layers import get_layer_count

import folder_paths
import comfy.model_management as mm
import comfy.utils

from llama_cpp import Llama

# llama-cpp-python >= 0.3.48 提供统一的 stateful speculative API。
# 旧版环境下保持节点可导入；只有用户实际启用 speculative 时才报版本错误。
try:
    from llama_cpp.llama_speculative import SpecConfig, SpeculativeType
except ImportError:
    SpecConfig = None
    SpeculativeType = None

# 导入多模态模块
import llama_cpp.llama_multimodal as mtmd_module
from llama_cpp.llama_multimodal import GenericMTMDChatHandler, MTMDChatHandler

# ---------- 增加 llama_backend_free 的尝试导入 ----------
try:
    from llama_cpp import llama_backend_free
except ImportError:
    llama_backend_free = None

# ========== 动态获取所有内置 MTMDChatHandler 子类 ==========
handler_class_map = {}
for attr_name in dir(mtmd_module):
    attr = getattr(mtmd_module, attr_name)
    if isinstance(attr, type) and issubclass(attr, MTMDChatHandler) and attr is not MTMDChatHandler:
        handler_class_map[attr.__name__] = attr

BUILTIN_CHAT_FORMATS = sorted([name for name in handler_class_map.keys() if name != "GenericMTMDChatHandler"])

# 获取节点同级目录下的 jinja 文件夹
NODE_DIR = os.path.dirname(os.path.abspath(__file__))
JINJA_DIR = os.path.join(NODE_DIR, "jinja")
os.makedirs(JINJA_DIR, exist_ok=True)
jinja_files = [f for f in os.listdir(JINJA_DIR) if f.endswith('.jinja')]
JINJA_FILE_LIST = ["None"] + jinja_files

chat_handlers = ["None", "Generic MTMD"] + BUILTIN_CHAT_FORMATS

# 本节点只暴露与当前“图片反推 / 文字扩写”直接相关、且由
# llama-cpp-python 原生 SpecConfig 提供的 speculative 模式。
# MTMD 当前支持 N-gram K / K4V；MTP / DFlash 系列由底层明确拒绝，
# 因此这里不实现任何节点侧 speculative engine。
SPECULATIVE_MODES = ["Disabled", "MTP", "N-gram K", "N-gram K4V"]


# ================== GGUF MTP 自动检测 ==================
# llama.cpp 当前通过 <architecture>.nextn_predict_layers 标记模型是否包含
# NextN/MTP prediction layers。这里仅解析 GGUF 的“元数据区”，不会加载权重，
# 因此可以在 Llama 实例创建前快速判断 MTP 是否可用。
# 参考：llama.cpp 的 GGUF metadata key 为 {arch}.nextn_predict_layers。
#
# 该实现不依赖可选的 gguf Python 包，避免 ComfyUI 环境因缺少 gguf-py 而无法启动。
import struct

_GGUF_TYPE_UINT8 = 0
_GGUF_TYPE_INT8 = 1
_GGUF_TYPE_UINT16 = 2
_GGUF_TYPE_INT16 = 3
_GGUF_TYPE_UINT32 = 4
_GGUF_TYPE_INT32 = 5
_GGUF_TYPE_FLOAT32 = 6
_GGUF_TYPE_BOOL = 7
_GGUF_TYPE_STRING = 8
_GGUF_TYPE_ARRAY = 9
_GGUF_TYPE_UINT64 = 10
_GGUF_TYPE_INT64 = 11
_GGUF_TYPE_FLOAT64 = 12


def _gguf_read_string(f):
    raw_len = f.read(8)
    if len(raw_len) != 8:
        raise ValueError("Unexpected EOF while reading GGUF string length")
    length = struct.unpack("<Q", raw_len)[0]
    if length > 16 * 1024 * 1024:
        raise ValueError(f"Unreasonable GGUF string length: {length}")
    raw = f.read(length)
    if len(raw) != length:
        raise ValueError("Unexpected EOF while reading GGUF string")
    return raw.decode("utf-8", errors="replace")


def _gguf_read_scalar(f, value_type):
    fmt = {
        _GGUF_TYPE_UINT8: "<B",
        _GGUF_TYPE_INT8: "<b",
        _GGUF_TYPE_UINT16: "<H",
        _GGUF_TYPE_INT16: "<h",
        _GGUF_TYPE_UINT32: "<I",
        _GGUF_TYPE_INT32: "<i",
        _GGUF_TYPE_FLOAT32: "<f",
        _GGUF_TYPE_BOOL: "<?",
        _GGUF_TYPE_UINT64: "<Q",
        _GGUF_TYPE_INT64: "<q",
        _GGUF_TYPE_FLOAT64: "<d",
    }
    if value_type == _GGUF_TYPE_STRING:
        return _gguf_read_string(f)
    if value_type == _GGUF_TYPE_ARRAY:
        subtype_raw = f.read(4)
        if len(subtype_raw) != 4:
            raise ValueError("Unexpected EOF while reading GGUF array type")
        subtype = struct.unpack("<I", subtype_raw)[0]
        raw_len = f.read(8)
        if len(raw_len) != 8:
            raise ValueError("Unexpected EOF while reading GGUF array length")
        length = struct.unpack("<Q", raw_len)[0]
        # MTP detection不需要数组值；逐项跳过仍能保持文件指针正确。
        if length > 10_000_000:
            raise ValueError(f"Unreasonable GGUF array length: {length}")
        for _ in range(length):
            _gguf_read_scalar(f, subtype)
        return None
    fmt = fmt.get(value_type)
    if fmt is None:
        raise ValueError(f"Unsupported GGUF value type: {value_type}")
    size = struct.calcsize(fmt)
    raw = f.read(size)
    if len(raw) != size:
        raise ValueError("Unexpected EOF while reading GGUF scalar")
    return struct.unpack(fmt, raw)[0]


def _detect_mtp_in_gguf(model_path: str) -> dict:
    """读取 GGUF 元数据并检测 nextn_predict_layers；失败时返回 unknown，而不是中断模型加载。"""
    result = {
        "supported": False,
        "known": False,
        "nextn_predict_layers": 0,
        "architecture": None,
        "metadata_key": None,
        "error": None,
    }
    try:
        with open(model_path, "rb") as f:
            magic = f.read(4)
            if magic != b"GGUF":
                result["error"] = "not a GGUF file"
                return result

            version_raw = f.read(4)
            counts_raw = f.read(16)
            if len(version_raw) != 4 or len(counts_raw) != 16:
                result["error"] = "truncated GGUF header"
                return result

            version = struct.unpack("<I", version_raw)[0]
            if version not in (1, 2, 3):
                result["error"] = f"unsupported GGUF version {version}"
                return result

            n_tensors, n_kv = struct.unpack("<QQ", counts_raw)
            # 这里只关心 metadata，不读取 tensor-info。
            del n_tensors
            architecture = None
            target_nextn_key = None
            target_nextn = 0

            for _ in range(n_kv):
                key = _gguf_read_string(f)
                value_type_raw = f.read(4)
                if len(value_type_raw) != 4:
                    raise ValueError("Unexpected EOF while reading GGUF metadata type")
                value_type = struct.unpack("<I", value_type_raw)[0]
                value = _gguf_read_scalar(f, value_type)

                if key == "general.architecture" and isinstance(value, str):
                    architecture = value
                    result["architecture"] = value

                # 不依赖 metadata 中 key 的排列顺序：官方 GGUF key 形式为
                # <architecture>.nextn_predict_layers。这样即使 architecture 元数据
                # 出现在该字段之后，也仍然能够检测到 MTP。
                elif key.endswith(".nextn_predict_layers"):
                    target_nextn_key = key
                    try:
                        target_nextn = int(value)
                    except (TypeError, ValueError):
                        target_nextn = 0
                    if architecture is None and "." in key:
                        architecture = key.rsplit(".", 1)[0]
                        result["architecture"] = architecture

            result["metadata_key"] = target_nextn_key
            result["nextn_predict_layers"] = max(0, target_nextn)
            result["supported"] = target_nextn > 0
            result["known"] = True
            return result
    except Exception as e:
        result["error"] = str(e)
        return result


def _detect_mtp_support(model_path: str) -> dict:
    """公开给节点内部使用的 MTP 检测入口。"""
    if not model_path or not os.path.isfile(model_path):
        return {
            "supported": False,
            "known": False,
            "nextn_predict_layers": 0,
            "architecture": None,
            "metadata_key": None,
            "error": "file not found",
        }
    return _detect_mtp_in_gguf(model_path)


class AnyType(str):
    def __ne__(self, __value: object) -> bool:
        return False


class LLAMA_CPP_STORAGE:
    llm = None
    chat_handler = None
    current_config = None

    @classmethod
    def clean(cls):
        """增强的清理方法，彻底释放模型及关联资源"""
        # 清理 chat_handler
        if cls.chat_handler is not None:
            try:
                # 1. 关闭 ExitStack（触发 mtmd_free）
                if hasattr(cls.chat_handler, '_exit_stack') and cls.chat_handler._exit_stack is not None:
                    try:
                        cls.chat_handler._exit_stack.close()
                    except Exception:
                        pass

                # 2. 遍历可能的 clip/mmproj 属性并尝试关闭
                clip_attrs = ["clip_model", "_clip_model", "mmproj", "_mmproj", "clf"]
                for attr_name in clip_attrs:
                    if hasattr(cls.chat_handler, attr_name):
                        attr = getattr(cls.chat_handler, attr_name)
                        if attr is not None:
                            if hasattr(attr, "close"):
                                try:
                                    attr.close()
                                except Exception:
                                    pass
                            elif hasattr(attr, "__del__"):
                                try:
                                    attr.__del__()
                                except Exception:
                                    pass
                            setattr(cls.chat_handler, attr_name, None)
                # 尝试调用 chat_handler 自身的 close（如果存在）
                if hasattr(cls.chat_handler, "close"):
                    try:
                        cls.chat_handler.close()
                    except Exception:
                        pass
            except Exception:
                pass
            del cls.chat_handler
            cls.chat_handler = None

        # 清理 Llama 实例
        if cls.llm is not None:
            try:
                cls.llm.close()
            except Exception:
                pass
            del cls.llm
            cls.llm = None

        cls.current_config = None
        gc.collect()
        gc.collect()  # 双重收集以打破循环引用

        # 调用 llama_backend_free（若可用且是最终清理）
        if llama_backend_free is not None:
            try:
                llama_backend_free()
            except Exception:
                pass

        # 清理 CUDA 缓存
        if torch.cuda.is_available():
            try:
                torch.cuda.empty_cache()
                torch.cuda.synchronize()
            except Exception:
                pass

        mm.soft_empty_cache()

    @classmethod
    def load_model(cls, config):
        # config 已经在 loader 中完成 JSON 合并；这里不再改变模型加载参数。
        config = dict(config)

        model = config["model"]
        mmproj = config["mmproj"]
        chat_handler_choice = config["chat_handler"]
        n_ctx = config.get("n_ctx", config.get("context_size", 16384))
        vram_limit = config.get("vram_limit", -1)
        image_min_tokens = config.get("image_min_tokens", 1024)
        image_max_tokens = config.get("image_max_tokens", 0)
        # Thinking is a per-request setting controlled by Llama-cpp Parameters.
        # Model initialization always uses the safe/default disabled template state.
        custom_template_file = config.get("custom_template_file", "None")
        chat_format_override_input = config.get("chat_format_override", "")
        ctx_checkpoints = config.get("ctx_checkpoints", 0)
        flash_attn = config.get("flash_attn", True)
        offload_kqv = config.get("offload_kqv", True)
        use_mmap = config.get("use_mmap", True)

        # ---------- 1. 解析 chat_format ----------
        final_chat_format = None
        if custom_template_file != "None":
            if chat_handler_choice != "Generic MTMD":
                print(f"[llama-cpp_vlm] WARNING: custom_template_file selected but chat_handler is '{chat_handler_choice}'. Automatically switching to 'Generic MTMD'.")
                chat_handler_choice = "Generic MTMD"
            jinja_path = os.path.join(JINJA_DIR, custom_template_file)
            if os.path.exists(jinja_path):
                try:
                    with open(jinja_path, 'r', encoding='utf-8') as f:
                        final_chat_format = f.read().strip()
                    print(f"[llama-cpp_vlm] Loaded custom jinja template from: {jinja_path}")
                except Exception as e:
                    print(f"[llama-cpp_vlm] ERROR reading custom jinja file: {e}")
            else:
                print(f"[llama-cpp_vlm] WARNING: Custom jinja file not found: {jinja_path}")

        if chat_handler_choice in BUILTIN_CHAT_FORMATS:
            if final_chat_format is None:
                pass
        if chat_handler_choice == "Generic MTMD" and final_chat_format is None and chat_format_override_input.strip():
            final_chat_format = chat_format_override_input.strip()
            print(f"[llama-cpp_vlm] Using manually entered template")

        # ---------- 2. 构建 chat_handler ----------
        mmproj_path = None
        if mmproj not in (None, "None"):
            mmproj_path = os.path.join(folder_paths.models_dir, 'LLM', mmproj)
            if not os.path.exists(mmproj_path):
                raise ValueError(f"mmproj file not found: {mmproj_path}")

        model_path = os.path.join(folder_paths.models_dir, 'LLM', model)
        n_gpu_layers = _resolve_n_gpu_layers(model_path, mmproj_path, config)

        cls.chat_handler = None

        if chat_handler_choice == "None":
            if mmproj_path is not None:
                raise ValueError("mmproj provided but chat_handler is 'None'. Please select 'Generic MTMD' or a built-in multimodal template.")
            cls.chat_handler = None
            print("[llama-cpp_vlm] Pure text mode: chat_handler set to None.")

        elif chat_handler_choice == "Generic MTMD":
            if mmproj_path is None:
                raise ValueError("mmproj not provided but 'Generic MTMD' selected. Please provide mmproj or choose 'None' for pure text.")
            handler_kwargs = {
                "mmproj_path": mmproj_path,
                "verbose": False,
                "image_min_tokens": image_min_tokens,
                "image_max_tokens": image_max_tokens,
                "chat_format": final_chat_format,
            }
            # Thinking is controlled at request time by Llama-cpp Parameters.
            extra_args = {"enable_thinking": False}
            handler_kwargs["extra_template_arguments"] = extra_args
            try:
                cls.chat_handler = GenericMTMDChatHandler(**handler_kwargs)
                print("[llama-cpp_vlm] Using GenericMTMDChatHandler with enable_thinking=False (runtime Parameters override)")
            except Exception as e:
                raise RuntimeError(f"Failed to instantiate GenericMTMDChatHandler: {e}")

        elif chat_handler_choice in BUILTIN_CHAT_FORMATS:
            if mmproj_path is None:
                raise ValueError(f"mmproj not provided but '{chat_handler_choice}' selected. Please provide mmproj.")
            handler_class = handler_class_map[chat_handler_choice]
            handler_kwargs = {
                "mmproj_path": mmproj_path,
                "verbose": False,
                "image_min_tokens": image_min_tokens,
                "image_max_tokens": image_max_tokens,
            }
            # 参数过滤：仅传递 handler 接受的参数
            sig = inspect.signature(handler_class.__init__)
            for param_name in ["enable_thinking", "add_vision_id", "preserve_thinking"]:
                if param_name in sig.parameters:
                    if param_name == "enable_thinking":
                        handler_kwargs[param_name] = False
                    elif param_name == "add_vision_id":
                        handler_kwargs[param_name] = True
                    elif param_name == "preserve_thinking":
                        handler_kwargs[param_name] = False
            try:
                cls.chat_handler = handler_class(**handler_kwargs)
                print(f"[llama-cpp_vlm] Instantiated {chat_handler_choice} with enable_thinking=False (runtime Parameters override)")
            except Exception as e:
                raise RuntimeError(f"Failed to instantiate {chat_handler_choice}: {e}")

        # ---------- 3. 加载 Llama 模型 ----------
        print(f"[llama-cpp_vlm] Loading model: {model}")
        print(f"[llama-cpp_vlm] n_gpu_layers = {n_gpu_layers}")

        chat_template_kwargs = {
            "enable_thinking": False,
            "add_vision_id": True,
        }
        print("[llama-cpp_vlm] chat_template_kwargs: enable_thinking=False (runtime Parameters override)")

        if not os.path.exists(model_path):
            raise FileNotFoundError(f"Model file not found: {model_path}")
        file_size = os.path.getsize(model_path) / (1024 ** 3)
        print(f"[llama-cpp_vlm] Model file size: {file_size:.2f} GB")

        verbose_llama = False  # 调试时可开启

        try:
            # 这里直接使用原节点已经验证过的 Llama 初始化参数。
            # 直接构造初始化参数，避免额外 helper 带来的版本耦合。
            # speculative 完全交给 llama-cpp-python 的原生 SpecConfig。
            # 0.4.0 milestone 已支持 MTMD + N-gram K/K4V；MTP/DFlash-family
            # 在 MTMD 路径仍由底层拒绝，因此这里只做能力边界判断，不复制 engine。
            speculative_config = _build_speculative_config(config)

            llama_init_kwargs = {
                "model_path": model_path,
                "chat_handler": cls.chat_handler,
                "n_gpu_layers": n_gpu_layers,
                "n_ctx": n_ctx,
                "chat_template_kwargs": chat_template_kwargs,
                "verbose": verbose_llama,
                "ctx_checkpoints": ctx_checkpoints,
                "flash_attn": flash_attn,
                "offload_kqv": offload_kqv,
                "use_mmap": use_mmap,
            }
            if speculative_config is not None:
                llama_init_kwargs["speculative"] = speculative_config

            print(
                "[llama-cpp_vlm] Llama init parameters: "
                + repr(llama_init_kwargs)
            )

            cls.llm = Llama(**llama_init_kwargs)
        except Exception as e:
            # 加载失败，彻底清理
            cls.clean()
            raise RuntimeError(
                f"Failed to load model from {model_path}. "
                f"File size: {file_size:.2f} GB. "
                f"use_mmap={use_mmap}. "
                f"Error: {e}"
            ) from e

        cls.current_config = config


any_type = AnyType("*")

if not hasattr(mm, "unload_all_models_backup"):
    mm.unload_all_models_backup = mm.unload_all_models
    def patched_unload_all_models(*args, **kwargs):
        LLAMA_CPP_STORAGE.clean()
        return mm.unload_all_models_backup(*args, **kwargs)
    mm.unload_all_models = patched_unload_all_models
    print("[llama-cpp_vlm] Model cleanup hook applied!")

llm_extensions = ['.ckpt', '.pt', '.bin', '.pth', '.safetensors', '.gguf']
folder_paths.folder_names_and_paths["LLM"] = ([os.path.join(folder_paths.models_dir, "LLM")], llm_extensions)

# ========== Prompt Presets (JSON-only runtime) ==========
# 默认预设：config/prompt_presets.json
# 用户预设：config/prompt_presets_user.json
# 运行时不依赖 support/prompt_enhancer_preset.py。

PROMPT_CONFIG_DIR = os.path.join(NODE_DIR, "config")
PROMPT_CONFIG_PATH = os.path.join(PROMPT_CONFIG_DIR, "prompt_presets.json")
PROMPT_USER_CONFIG_PATH = os.path.join(PROMPT_CONFIG_DIR, "prompt_presets_user.json")


def _load_prompt_json_file(path):
    """Read a prompt preset JSON file; invalid/missing files are treated as empty."""
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("root must be a JSON object")
        return data
    except Exception as e:
        print(f"[llama-cpp_vlm] WARNING: Failed to load prompt preset JSON: {path}\n    Error: {e}")
        return {}


def _get_prompt_section(data, primary_key, legacy_key=None):
    section = data.get(primary_key, {})
    if not isinstance(section, dict) and legacy_key:
        section = data.get(legacy_key, {})
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if isinstance(k, str) and isinstance(v, str)}


def _merge_prompt_sections(base, override):
    result = dict(base)
    result.update(override)
    return result


def _load_prompt_presets(verbose=True):
    os.makedirs(PROMPT_CONFIG_DIR, exist_ok=True)
    default_data = _load_prompt_json_file(PROMPT_CONFIG_PATH)
    user_data = _load_prompt_json_file(PROMPT_USER_CONFIG_PATH)

    system_prompts = _get_prompt_section(default_data, "_system_prompts", "system_prompts")
    image_prompts = _get_prompt_section(default_data, "_image_prompts", "image_prompts")
    text_prompts = _get_prompt_section(default_data, "_text_prompts", "text_prompts")

    system_prompts = _merge_prompt_sections(system_prompts, _get_prompt_section(user_data, "_system_prompts", "system_prompts"))
    image_prompts = _merge_prompt_sections(image_prompts, _get_prompt_section(user_data, "_image_prompts", "image_prompts"))
    text_prompts = _merge_prompt_sections(text_prompts, _get_prompt_section(user_data, "_text_prompts", "text_prompts"))

    if verbose:
        print(
            "[llama-cpp_vlm] Prompt presets loaded: "
            f"system={len(system_prompts)}, image={len(image_prompts)}, text={len(text_prompts)}, "
            f"user_config={'yes' if os.path.isfile(PROMPT_USER_CONFIG_PATH) else 'no'}"
        )
    return system_prompts, image_prompts, text_prompts


system_prompt_presets = {}
preset_prompts = {}
text_preset_prompts = {}
preset_tags = []
text_preset_tags = []
preset_map = {}


def _refresh_prompt_presets(log=False):
    """重新读取两个 JSON，保证用户修改配置后无需重新导入 Python 模块。"""
    global system_prompt_presets, preset_prompts, text_preset_prompts
    global preset_tags, text_preset_tags, preset_map

    system_prompt_presets, preset_prompts, text_preset_prompts = _load_prompt_presets(verbose=log)
    preset_tags = list(preset_prompts.keys())
    text_preset_tags = list(text_preset_prompts.keys())
    preset_map = dict(system_prompt_presets)
    return system_prompt_presets, preset_prompts, text_preset_prompts


_refresh_prompt_presets(log=True)


def comfy_tensor_to_np(image_tensor):
    return (torch.clamp(image_tensor * 255.0, 0.0, 255.0)
            .cpu().numpy().astype(np.uint8).squeeze())


def image2base64(image_np):
    img = Image.fromarray(image_np)
    buffered = io.BytesIO()
    img.save(buffered, format="JPEG", quality=85)
    return base64.b64encode(buffered.getvalue()).decode('utf-8')


def parse_json(json_str):
    json_output = json_str.strip()
    if "```json" in json_output:
        parts = json_output.split("```json")
        if len(parts) > 1:
            json_output = parts[1].split("```")[0]
    elif "```" in json_output:
        json_output = json_output.split("```")[1].split("```")[0]
    try:
        parsed = json.loads(json_output.strip())
        return parsed if isinstance(parsed, list) else [parsed]
    except Exception as e:
        raise ValueError(f"Unable to load JSON data!\n{e}\nRaw: {json_str[:300]}")


def scale_image(image_tensor: torch.Tensor, max_size: int = 128):
    img_np = comfy_tensor_to_np(image_tensor)
    img_pil = Image.fromarray(img_np)
    w, h = img_pil.size
    scale = min(max_size / max(w, h), 1.0)
    if scale < 1.0:
        new_w, new_h = int(w * scale), int(h * scale)
        img_pil = img_pil.resize((new_w, new_h), Image.Resampling.LANCZOS)
    return np.array(img_pil)


def qwen3bbox(image, json, coord_scale=1000):
    img = Image.fromarray(comfy_tensor_to_np(image))
    bboxes = []
    for item in json:
        x0, y0, x1, y1 = item["bbox_2d"]
        x0 = x0 / coord_scale * img.width
        y0 = y0 / coord_scale * img.height
        x1 = x1 / coord_scale * img.width
        y1 = y1 / coord_scale * img.height
        bboxes.append((x0, y0, x1, y1))
    return bboxes


def draw_bbox(image, json, mode, coord_scale=1000):
    label_colors = {}
    img = Image.fromarray(comfy_tensor_to_np(image))
    draw = ImageDraw.Draw(img)
    for item in json:
        try:
            label = item["label"]
        except Exception:
            try:
                label = item["text_content"]
            except Exception:
                label = "bbox"
        x0, y0, x1, y1 = item["bbox_2d"]
        if mode in ["Qwen3-VL", "Qwen2.5-VL"]:
            x0 = x0 / coord_scale * img.width
            y0 = y0 / coord_scale * img.height
            x1 = x1 / coord_scale * img.width
            y1 = y1 / coord_scale * img.height
        bbox = (x0, y0, x1, y1)
        if label not in label_colors:
            label_colors[label] = tuple(random.randint(80, 180) for _ in range(3))
        color = label_colors[label]
        draw.rectangle(bbox, outline=color, width=4)
        text_y = max(0, y0 - 10)
        text_size = draw.textbbox((x0, text_y), label)
        draw.rectangle([text_size[0], text_size[1]-2, text_size[2]+4, text_size[3]+2], fill=color)
        draw.text((x0+2, text_y), label, fill=(255, 255, 255))
    return torch.from_numpy(np.array(img).astype(np.float32) / 255.0).unsqueeze(0)


def frames_to_mp4_base64(frames: list, fps: int = 2) -> str:
    tmp_dir = tempfile.mkdtemp()
    img_pattern = os.path.join(tmp_dir, "frame_%05d.png")
    for idx, frame in enumerate(frames):
        img = Image.fromarray(frame)
        img.save(img_pattern % idx)
    output_path = os.path.join(tmp_dir, "output.mp4")
    cmd = [
        "ffmpeg", "-y",
        "-framerate", str(fps),
        "-i", img_pattern,
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
        output_path
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"ffmpeg encoding failed: {e.stderr.decode()}")
    with open(output_path, "rb") as f:
        video_bytes = f.read()
    b64 = base64.b64encode(video_bytes).decode()
    import shutil
    shutil.rmtree(tmp_dir)
    return f"data:video/mp4;base64,{b64}"


def clean_model_output(text: str) -> str:
    """
    清理模型输出中的思考/分析内容，只保留最终回答。

    重点兼容 Qwen/llama.cpp 常见的：
        <think>...</think>
        <thinking>...</thinking>
        <analysis>...</analysis>
        <reasoning>...</reasoning>

    即使 reasoning 开启，也默认尝试剥离这些隐藏思考块；这样最终输出
    更适合直接接入 ComfyUI 的生图提示词节点。
    """
    if text is None:
        return ""

    result = str(text).strip()

    # 完整标签块：优先整块删除。
    block_tags = ("think", "thinking", "analysis", "reasoning")
    for tag in block_tags:
        result = re.sub(
            rf"<\s*{tag}\s*>.*?<\s*/\s*{tag}\s*>",
            "",
            result,
            flags=re.DOTALL | re.IGNORECASE,
        )

    # 删除残留的开闭标签。
    for tag in block_tags:
        result = re.sub(
            rf"<\s*/?\s*{tag}\s*>",
            "",
            result,
            flags=re.IGNORECASE,
        )

    # 一些模型不用 XML 标签，而是输出：
    #   Reasoning: ...
    #   Final Answer: ...
    # 如果能识别出明确的最终答案分界，只保留最终答案部分。
    final_marker_pattern = re.compile(
        r"(?:^|\n)\s*(?:final\s+(?:answer|response)|最终答案|最终提示词)\s*[:：]\s*",
        flags=re.IGNORECASE,
    )
    if re.match(
        r"^\s*(?:thinking|analysis|reasoning|思考过程|分析过程)\s*[:：]",
        result,
        flags=re.IGNORECASE,
    ):
        marker = final_marker_pattern.search(result)
        if marker:
            result = result[marker.end():]
        else:
            # 没有明确最终答案标记时，只移除第一行的前缀；避免把正常正文误删。
            result = re.sub(
                r"^\s*(?:thinking|analysis|reasoning|思考过程|分析过程)\s*[:：]\s*",
                "",
                result,
                count=1,
                flags=re.IGNORECASE,
            )
    else:
        # 去掉常见的“最终答案”前缀，但仅限开头。
        result = re.sub(
            r"^\s*(?:final answer|final response|最终答案|最终提示词)\s*[:：]\s*",
            "",
            result,
            count=1,
            flags=re.IGNORECASE,
        )

    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()


# 保留旧函数名，兼容可能引用它的旧工作流/扩展。
def clean_think_tags(text: str) -> str:
    return clean_model_output(text)



# ================== 模型同名 JSON 配置 ==================

# V8 的 JSON 只负责“生成质量相关”的模型专属参数。
# 模型加载参数（n_ctx、n_gpu_layers、flash_attn、jinja 等）继续使用
# llama_cpp_model_loader / llama-cpp-python 自身的默认与工作流设置。
#
# 查找：
#   <模型所在目录>/configs/<模型文件名去掉扩展名>.json
#
# 例如：
#   models/LLM/GGUF/qwen3.5-9b.Q8_0.gguf
#   models/LLM/GGUF/configs/qwen3.5-9b.Q8_0.json

MODEL_GENERATION_CONFIG_KEYS = {
    # 模型专属配置负责常用生成/采样参数。
    # 思考控制不放入模型 JSON，而统一由 Llama-cpp Parameters 控制。
    "temperature",
    "top_k",
    "top_p",
    "min_p",
    "presence_penalty",
    "repetition_penalty",
}


# 节点统一默认参数：模型 JSON 不需要重复填写这些项目。
DEFAULT_GENERATION_PARAMETERS = {
    "max_tokens": 1024,
    "min_p": 0.05,
    "presence_penalty": 0.0,
}


def _model_config_path(model_path: str) -> str:
    model_dir = os.path.dirname(model_path)
    model_name = os.path.splitext(os.path.basename(model_path))[0]
    return os.path.join(model_dir, "configs", f"{model_name}.json")


def _load_model_json_config(model_path: str):
    """读取模型同名 JSON；不存在时返回空配置，不影响节点运行。"""
    config_path = _model_config_path(model_path)

    if not os.path.isfile(config_path):
        return {}, config_path

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            raw_text = f.read()
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as e:
            # 兼容用户常见的 JSON 尾逗号：
            #   { "temperature": 0.7, }
            # 严格 JSON 不允许尾逗号，但配置文件可以安全地做一次宽容解析。
            relaxed_text = re.sub(r",\s*([}\]])", r"\1", raw_text)
            data = json.loads(relaxed_text)
            print(
                f"[llama-cpp_vlm] WARNING: Model config contained a trailing comma; "
                f"accepted in relaxed mode: {config_path}"
            )
    except Exception as e:
        print(
            f"[llama-cpp_vlm] WARNING: Failed to load model config: "
            f"{config_path}\n    Error: {e}"
        )
        return {}, config_path

    if not isinstance(data, dict):
        print(
            f"[llama-cpp_vlm] WARNING: Model config must be a JSON object: "
            f"{config_path}"
        )
        return {}, config_path

    # JSON 只接收生成/采样参数；thinking 控制统一由 Llama-cpp Parameters 管理，
    # 避免模型 JSON 隐式改变工作流的思考策略。
    unknown_keys = sorted(set(data) - MODEL_GENERATION_CONFIG_KEYS)
    if unknown_keys:
        print(
            f"[llama-cpp_vlm] WARNING: Ignoring unsupported model-config keys "
            f"in {config_path}: {', '.join(unknown_keys)}"
        )

    filtered = {k: data[k] for k in data if k in MODEL_GENERATION_CONFIG_KEYS}
    print(f"[llama-cpp_vlm] Loaded model generation config: {config_path}")
    return filtered, config_path



def _as_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on", "enable", "enabled"}:
            return True
        if normalized in {"false", "0", "no", "off", "disable", "disabled"}:
            return False
    return default


def _normalize_generation_config(raw_config: dict) -> dict:
    """规范化 V8 模型专属生成配置。

    设计原则：JSON 只保存需要按模型区分的生成/采样参数；
    思考开关统一由 Llama-cpp Parameters 控制。
    """
    cfg = dict(raw_config or {})

    if "repetition_penalty" not in cfg and "repeat_penalty" in cfg:
        cfg["repetition_penalty"] = cfg["repeat_penalty"]

    float_keys = {
        "temperature",
        "top_p",
        "min_p",
        "presence_penalty",
        "repetition_penalty",
    }
    for key in float_keys:
        if key in cfg:
            try:
                cfg[key] = float(cfg[key])
            except (TypeError, ValueError):
                print(
                    f"[llama-cpp_vlm] WARNING: Invalid {key}={cfg[key]!r}; "
                    "ignoring this config value."
                )
                cfg.pop(key, None)

    if "top_k" in cfg:
        try:
            cfg["top_k"] = int(cfg["top_k"])
        except (TypeError, ValueError):
            print(
                f"[llama-cpp_vlm] WARNING: Invalid top_k={cfg['top_k']!r}; "
                "ignoring this config value."
            )
            cfg.pop("top_k", None)

    # 向后兼容旧 JSON：repeat_penalty 只作为输入别名，不保留到运行配置。
    cfg.pop("repeat_penalty", None)
    return cfg


def _resolve_reasoning(config: dict) -> bool:
    """兼容旧工作流：根据旧的 reasoning 字段判断是否启用思考。"""
    return _as_bool(config.get("reasoning", False), False)


def _resolve_runtime_reasoning_budget(parameters: dict, default_enabled: bool = False) -> int:
    """解析本次请求的 reasoning_budget。

    -1：禁用 reasoning-budget sampler，由模型/模板自行决定。
     0：第一段 reasoning 立即结束。
    N>0：第一段 reasoning 最多生成 N tokens。
    """
    if parameters and "reasoning_budget" in parameters:
        try:
            return int(parameters["reasoning_budget"])
        except (TypeError, ValueError):
            print(
                f"[llama-cpp_vlm] WARNING: Invalid reasoning_budget="
                f"{parameters['reasoning_budget']!r}; falling back to default."
            )
    return -1 if default_enabled else 0


def _apply_runtime_thinking_parameters(parameters: dict):
    """将 Parameters 中的 thinking 开关应用到已加载的 chat handler。"""
    if not parameters or LLAMA_CPP_STORAGE.chat_handler is None:
        return

    handler = LLAMA_CPP_STORAGE.chat_handler

    if "enable_thinking" in parameters:
        enabled = _as_bool(parameters.get("enable_thinking"), False)

        extra_args = getattr(handler, "extra_template_arguments", None)
        if isinstance(extra_args, dict):
            extra_args["enable_thinking"] = enabled

        if hasattr(handler, "enable_thinking"):
            try:
                handler.enable_thinking = enabled
            except Exception:
                pass

    if "preserve_thinking" in parameters and hasattr(handler, "preserve_thinking"):
        try:
            handler.preserve_thinking = _as_bool(
                parameters.get("preserve_thinking"), False
            )
        except Exception:
            pass


def _extract_generation_parameters(config: dict) -> dict:
    result = {}
    for key in (
        "temperature",
        "top_k",
        "top_p",
        "min_p",
        "presence_penalty",
        "repetition_penalty",
    ):
        if key in config:
            result[key] = config[key]
    return result


def _sanitize_generation_parameters(parameters: dict) -> dict:
    result = dict(parameters or {})

    # 以下字段由节点在 create_chat_completion 边界处理，不直接作为 sampler 参数传入。
    for internal_key in (
        "enable_thinking",
        "preserve_thinking",
    ):
        result.pop(internal_key, None)

    # JSON 与 UI 节点均使用 repetition_penalty；llama.cpp API 使用 repeat_penalty。
    if "repetition_penalty" in result and "repeat_penalty" not in result:
        result["repeat_penalty"] = result["repetition_penalty"]
    result.pop("repetition_penalty", None)

    # 兼容旧版本的 min_p=0 行为。
    if result.get("min_p", 0) == 0:
        result.pop("min_p", None)

    return result


# llama-cpp-python API 兼容信息只在运行时探测一次。
# 全局字典定义（替换原来的 None 初始化）
_CHAT_COMPLETION_API_MAP = None

def _prepare_chat_completion_parameters(parameters: dict) -> dict:
    """在 create_chat_completion() 边界做 API 参数兼容。"""
    global _CHAT_COMPLETION_API_MAP

    result = _sanitize_generation_parameters(parameters)

    if _CHAT_COMPLETION_API_MAP is None:
        try:
            sig = inspect.signature(LLAMA_CPP_STORAGE.llm.create_chat_completion)
            accepted = set(sig.parameters.keys())
            has_var_keyword = any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            )
            _CHAT_COMPLETION_API_MAP = {
                "accepted": accepted,
                "has_var_keyword": has_var_keyword,
                "supports_reasoning_budget": has_var_keyword or "reasoning_budget" in accepted,
            }
            print("[llama-cpp_vlm] create_chat_completion compatibility initialized.")
        except Exception as e:
            _CHAT_COMPLETION_API_MAP = {
                "accepted": set(),
                "has_var_keyword": True,
                "supports_reasoning_budget": True,
            }
            print(
                f"[llama-cpp_vlm] WARNING: Cannot inspect create_chat_completion: {e}; "
                "using fallback (all parameters allowed)."
            )

    if not _CHAT_COMPLETION_API_MAP["has_var_keyword"]:
        accepted = _CHAT_COMPLETION_API_MAP["accepted"]
        result = {k: v for k, v in result.items() if k in accepted}

    return result


def _spec_type_from_name(name: str):
    if SpeculativeType is None:
        return None
    mapping = {
        "MTP": "DRAFT_MTP",
        "N-gram K": "NGRAM_MAP_K",
        "N-gram K4V": "NGRAM_MAP_K4V",
    }
    attr = mapping.get(name)
    return getattr(SpeculativeType, attr, None) if attr else None


def _build_speculative_config(config: dict):
    """仅构造 llama-cpp-python 原生 SpecConfig，不在节点侧实现 speculative engine。

    0.4.0 milestone 的 MTMD 边界由底层定义：
      - NGRAM_MAP_K / NGRAM_MAP_K4V：支持 MTMD prefill；
      - MTP / DFlash-family：MTMD 当前拒绝。
    """
    mode = config.get("speculative_mode", "Disabled")
    if mode == "Disabled":
        return None

    if config.get("_is_mtmd") and mode == "MTP":
        print(
            "[llama-cpp_vlm] MTP is not supported by MTMD prefill in the current "
            "llama-cpp-python; disabling speculative decoding for this model."
        )
        return None

    if mode == "MTP" and config.get("_mtp_available") is False:
        print("[llama-cpp_vlm] MTP unavailable after GGUF detection; speculative decoding disabled.")
        return None

    if SpecConfig is None or SpeculativeType is None:
        raise RuntimeError(
            "Speculative decoding requires llama-cpp-python >= 0.3.48. "
            "Please upgrade JamePeng/llama-cpp-python before enabling it."
        )

    spec_type = _spec_type_from_name(mode)
    if spec_type is None:
        raise RuntimeError(f"Unsupported speculative mode: {mode}")

    common_kwargs = {
        "spec_type": spec_type,
        "draft_n_max": int(config.get("speculative_draft_n_max", 2)),
    }

    if mode == "MTP":
        draft_model = config.get("speculative_draft_model", "None")
        if draft_model and draft_model != "None":
            common_kwargs["draft_model_path"] = os.path.join(
                folder_paths.models_dir, "LLM", draft_model
            )
            common_kwargs["draft_n_gpu_layers"] = config.get("speculative_draft_n_gpu_layers", "all")

    elif mode in ("N-gram K", "N-gram K4V"):
        common_kwargs.update({
            "ngram_size_n": int(config.get("ngram_size_n", 8)),
            "ngram_size_m": int(config.get("ngram_size_m", 16)),
            "ngram_min_hits": int(config.get("ngram_min_hits", 1)),
        })
        if mode == "N-gram K4V":
            common_kwargs["ngram_max_entries_per_key"] = int(
                config.get("ngram_max_entries_per_key", 4)
            )

    try:
        spec = SpecConfig(**common_kwargs)
    except TypeError:
        # 某些过渡版本字段可能略有差异；这里至少保留核心 spec_type/draft_n_max。
        fallback = {
            "spec_type": spec_type,
            "draft_n_max": int(config.get("speculative_draft_n_max", 2)),
        }
        if mode in ("N-gram K", "N-gram K4V"):
            fallback.update({
                "ngram_size_n": int(config.get("ngram_size_n", 8)),
                "ngram_size_m": int(config.get("ngram_size_m", 16)),
                "ngram_min_hits": int(config.get("ngram_min_hits", 1)),
            })
        spec = SpecConfig(**fallback)

    print(f"[llama-cpp_vlm] Speculative enabled: mode={mode}, config={common_kwargs}")
    return spec


def _create_chat_completion(messages, seed, reasoning_budget, parameters):
    """统一调用入口；Parameters 可在单次请求覆盖 thinking/reasoning。"""
    parameters = dict(parameters or {})
    _apply_runtime_thinking_parameters(parameters)

    if "reasoning_budget" in parameters:
        try:
            reasoning_budget = int(parameters["reasoning_budget"])
        except (TypeError, ValueError):
            pass

    kwargs = _prepare_chat_completion_parameters(parameters)

    global _CHAT_COMPLETION_API_MAP
    if _CHAT_COMPLETION_API_MAP is None:
        _prepare_chat_completion_parameters({})

    if _CHAT_COMPLETION_API_MAP["supports_reasoning_budget"]:
        kwargs["reasoning_budget"] = int(reasoning_budget)

    return LLAMA_CPP_STORAGE.llm.create_chat_completion(
        messages=messages,
        seed=seed,
        **kwargs,
    )


def _resolve_n_gpu_layers(model_path: str, mmproj_path: str, config: dict) -> int:
    """
    解析 n_gpu_layers。

    优先级：
        JSON n_gpu_layers > 原有 vram_limit 自动计算 > -1
    """
    if "n_gpu_layers" in config:
        try:
            return int(config["n_gpu_layers"])
        except (TypeError, ValueError):
            print(
                f"[llama-cpp_vlm] WARNING: Invalid n_gpu_layers="
                f"{config['n_gpu_layers']!r}; falling back to VRAM calculation."
            )

    vram_limit = config.get("vram_limit", -1)

    n_gpu_layers = -1
    if mmproj_path is not None and vram_limit != -1:
        try:
            gguf_layers = get_layer_count(model_path) or 32
            gguf_size = os.path.getsize(model_path) * 1.2 / (1024 ** 3)
            gguf_layer_size = max(gguf_size / gguf_layers, 0.05)
            mmproj_size = os.path.getsize(mmproj_path) * 1.2 / (1024 ** 3)

            if vram_limit - mmproj_size <= 0:
                print("[llama-cpp_vlm] VRAM limit too low, forcing CPU offload.")
                n_gpu_layers = 0
            else:
                n_gpu_layers = min(
                    gguf_layers,
                    max(
                        1,
                        int((vram_limit - mmproj_size) / gguf_layer_size),
                    ),
                )
        except Exception as e:
            print(
                f"[llama-cpp_vlm] VRAM calculation failed: {e}, "
                f"falling back to -1"
            )
            n_gpu_layers = -1

    return n_gpu_layers


def _build_runtime_parameters(config: dict, custom_parameters=None,
                              defaults=None) -> dict:
    """
    构造最终 create_chat_completion 参数。

    优先级：
        JSON 模型配置
            ↓
        节点内兼容默认值
            ↓
        llama_cpp_parameters 显式覆盖

    这里的“显式覆盖”意味着 parameters 节点连接后，它提供的字段会覆盖 JSON。
    """
    json_parameters = _extract_generation_parameters(config)

    # 兼容原代码在没有 JSON 时使用的默认值。
    final_parameters = {}
    if defaults:
        final_parameters.update(defaults)
    final_parameters.update(json_parameters)

    if custom_parameters is not None:
        # V8 Parameters 节点保持轻量；同时兼容其他扩展传入的字典。
        final_parameters.update(custom_parameters)

    return _sanitize_generation_parameters(final_parameters)



# ================== 模型缓存策略 ==================

def _should_offload_after_inference(config: dict, force_offload: bool) -> bool:
    """解析最终缓存策略，同时兼容旧工作流的 force_offload 输入。"""
    mode = config.get("model_cache_mode", "Auto")
    if mode == "Keep VRAM":
        return False
    if mode == "Offload":
        return True
    return bool(force_offload)


# ================== 核心节点 ==================

class llama_cpp_model_loader:
    @classmethod
    def INPUT_TYPES(s):
        all_llms = folder_paths.get_filename_list("LLM")
        model_list = [f for f in all_llms if "mmproj" not in f.lower()]
        mmproj_list = ["None"] + [f for f in all_llms if "mmproj" in f.lower()]
        spec_draft_model_list = ["None"] + model_list
        return {
            "required": {
                "model": (model_list,),
                "mmproj": (mmproj_list, {"default": "None"}),
                "chat_handler": (chat_handlers, {"default": "Generic MTMD"}),
                "n_ctx": ("INT", {"default": 16384, "min": 1024, "max": 327680, "step": 128}),
                "vram_limit": ("INT", {"default": -1, "min": -1, "max": 1024, "step": 1}),
                "image_min_tokens": ("INT", {"default": 1024, "min": 0, "max": 4096, "step": 32}),
                "image_max_tokens": ("INT", {"default": 0, "min": 0, "max": 4096, "step": 32}),
                "custom_template_file": (JINJA_FILE_LIST, {"default": "None"}),
                "chat_format_override": ("STRING", {
                    "default": "",
                    "multiline": True,
                    "placeholder": "Paste custom template content here (only used when chat_handler is 'Generic MTMD' and no file selected)"
                }),
                "ctx_checkpoints": ("INT", {"default": 0, "min": 0, "max": 32, "step": 1}),
                "flash_attn": ("BOOLEAN", {"default": True}),
                "offload_kqv": ("BOOLEAN", {"default": True}),
                "use_mmap": ("BOOLEAN", {"default": True}),
                # 缓存策略：Auto 保留旧版 force_offload 行为。
                "model_cache_mode": (["Auto", "Keep VRAM", "Offload"], {"default": "Auto"}),
                # V8 speculative：默认关闭，避免影响已有工作流。
                "speculative_mode": (SPECULATIVE_MODES, {"default": "Disabled"}),
                "speculative_draft_model": (spec_draft_model_list, {"default": "None"}),
                "speculative_draft_n_max": ("INT", {"default": 2, "min": 1, "max": 64, "step": 1}),
                "ngram_size_n": ("INT", {"default": 8, "min": 1, "max": 64, "step": 1}),
                "ngram_size_m": ("INT", {"default": 16, "min": 1, "max": 128, "step": 1}),
                "ngram_min_hits": ("INT", {"default": 1, "min": 1, "max": 32, "step": 1}),
                "ngram_max_entries_per_key": ("INT", {"default": 4, "min": 1, "max": 16, "step": 1}),
            }
        }
    RETURN_TYPES = ("LLAMACPPMODEL",)
    RETURN_NAMES = ("llama_model",)
    FUNCTION = "loadmodel"
    CATEGORY = "llama-cpp-vlm"

    def loadmodel(self, model, mmproj, chat_handler, n_ctx, vram_limit,
                  image_min_tokens, image_max_tokens,
                  custom_template_file, chat_format_override,
                  ctx_checkpoints, flash_attn, offload_kqv, use_mmap,
                  model_cache_mode="Auto",
                  speculative_mode="Disabled", speculative_draft_model="None",
                  speculative_draft_n_max=2, ngram_size_n=8, ngram_size_m=16,
                  ngram_min_hits=1, ngram_max_entries_per_key=4):

        model_path = os.path.join(folder_paths.models_dir, "LLM", model)

        if not os.path.exists(model_path):
            raise FileNotFoundError(f"Model file not found: {model_path}")

        # 自动读取：
        #   <model_dir>/configs/<model_stem>.json
        raw_model_config, model_config_path = _load_model_json_config(model_path)
        model_config = _normalize_generation_config(raw_model_config)

        # 模型加载配置完全由节点 UI / llama-cpp 默认值负责。
        # JSON 只注入四项模型专属采样参数；其余模型加载设置由 UI/llama_cpp 默认值控制。
        custom_config = {
            "model": model,
            "mmproj": mmproj,
            "chat_handler": chat_handler,
            "n_ctx": n_ctx,
            "vram_limit": vram_limit,
            "image_min_tokens": image_min_tokens,
            "image_max_tokens": image_max_tokens,
            "custom_template_file": custom_template_file,
            "chat_format_override": chat_format_override,
            "ctx_checkpoints": ctx_checkpoints,
            "flash_attn": flash_attn,
            "offload_kqv": offload_kqv,
            "use_mmap": use_mmap,
            "model_cache_mode": model_cache_mode,
            "_is_mtmd": mmproj not in (None, "None"),
            "speculative_mode": speculative_mode,
            "speculative_draft_model": speculative_draft_model,
            "speculative_draft_n_max": speculative_draft_n_max,
            "ngram_size_n": ngram_size_n,
            "ngram_size_m": ngram_size_m,
            "ngram_min_hits": ngram_min_hits,
            "ngram_max_entries_per_key": ngram_max_entries_per_key,
        }

        # MTMD speculative 能力边界由 llama-cpp-python 0.4.x 提供：
        # N-gram K/K4V 可用于 MTMD prefill；MTP 当前不支持 MTMD。
        # 因此仅在确实需要时做 MTP GGUF 检测，避免无意义的解析。
        if custom_config["_is_mtmd"] and speculative_mode == "MTP":
            print(
                "[llama-cpp_vlm] MTP selected for an MTMD model, but current "
                "llama-cpp-python supports MTMD speculative prefill only for N-gram K/K4V. "
                "MTP will be disabled automatically."
            )
            custom_config["speculative_mode"] = "Disabled"

        effective_speculative_mode = custom_config.get("speculative_mode", "Disabled")

        # MTP 自动检测：仅在最终仍选择 MTP 时执行，避免普通模型加载增加额外开销。
        # 对嵌入式 MTP：检查目标模型本身；对独立 MTP GGUF：检查 draft model。
        mtp_detection = {
            "target": _detect_mtp_support(model_path) if effective_speculative_mode == "MTP" else None,
            "draft": None,
        }
        if effective_speculative_mode == "MTP" and speculative_draft_model != "None":
            draft_model_path = os.path.join(folder_paths.models_dir, "LLM", speculative_draft_model)
            if not os.path.isfile(draft_model_path):
                raise FileNotFoundError(f"MTP draft model not found: {draft_model_path}")
            mtp_detection["draft"] = _detect_mtp_support(draft_model_path)

        if effective_speculative_mode == "MTP":
            target_supported = bool(mtp_detection["target"] and mtp_detection["target"].get("supported"))
            draft_supported = bool(mtp_detection["draft"] and mtp_detection["draft"].get("supported"))
            mtp_available = target_supported or draft_supported

            custom_config["_mtp_target_detected"] = target_supported
            custom_config["_mtp_target_layers"] = (
                mtp_detection["target"].get("nextn_predict_layers", 0) if mtp_detection["target"] else 0
            )
            custom_config["_mtp_draft_detected"] = draft_supported
            custom_config["_mtp_draft_layers"] = (
                mtp_detection["draft"].get("nextn_predict_layers", 0) if mtp_detection["draft"] else 0
            )

            if not mtp_available:
                target_error = mtp_detection["target"].get("error") if mtp_detection["target"] else None
                draft_error = mtp_detection["draft"].get("error") if mtp_detection["draft"] else None
                detection_errors = "; ".join(x for x in (target_error, draft_error) if x)
                print(
                    "[llama-cpp_vlm] WARNING: MTP was selected, but no NextN/MTP layers "
                    f"were detected in the target/draft GGUF. Automatically disabling MTP. "
                    f"Details: {detection_errors or 'nextn_predict_layers <= 0'}"
                )
                custom_config["speculative_mode"] = "Disabled"
                custom_config["_mtp_available"] = False
            else:
                source = "target model" if target_supported else "draft model"
                layers = (
                    mtp_detection["target"].get("nextn_predict_layers", 0) if target_supported
                    else mtp_detection["draft"].get("nextn_predict_layers", 0)
                )
                print(
                    f"[llama-cpp_vlm] MTP detected in {source}: "
                    f"nextn_predict_layers={layers}."
                )
                custom_config["_mtp_available"] = True
        else:
            custom_config["_mtp_available"] = None

        # 思考控制不属于 Model Loader；未连接 Parameters 时默认关闭。
        custom_config.update(_extract_generation_parameters(model_config))
        custom_config["_model_config_path"] = model_config_path
        custom_config["_model_config_loaded"] = bool(model_config)
        custom_config["_model_path"] = model_path

        if model_config:
            print(
                "[llama-cpp_vlm] Model-specific configuration is active: "
                f"{model_config_path}"
            )

        # 给出最终关键参数日志，方便确认 JSON 是否真正生效。
        print(
            "[llama-cpp_vlm] Effective generation config: "
            f"temperature={custom_config.get('temperature', 'default')}, "
            f"top_k={custom_config.get('top_k', 'default')}, "
            f"top_p={custom_config.get('top_p', 'default')}, "
            f"min_p={custom_config.get('min_p', 'default')}, "
            f"presence_penalty={custom_config.get('presence_penalty', 'default')}, "
            f"repetition_penalty={custom_config.get('repetition_penalty', 'default')}, "
            "reasoning=runtime Parameters (default off), "
            f"speculative={custom_config.get('speculative_mode', 'Disabled')}"
        )

        if not LLAMA_CPP_STORAGE.llm or LLAMA_CPP_STORAGE.current_config != custom_config:
            print("[llama-cpp_vlm] Configuration changed or new load. Cleaning old instances...")
            LLAMA_CPP_STORAGE.clean()
            try:
                LLAMA_CPP_STORAGE.load_model(custom_config)
            except Exception as e:
                LLAMA_CPP_STORAGE.clean()
                mm.soft_empty_cache()
                print(f"[llama-cpp_vlm] Model loading failed: {e}")
                raise RuntimeError(f"Model loading failed: {e}") from e

            LLAMA_CPP_STORAGE.current_config = custom_config

        return (custom_config,)



class llama_cpp_instruct_adv:
    @classmethod
    def INPUT_TYPES(s):
        _refresh_prompt_presets()
        return {
            "required": {
                "llama_model": ("LLAMACPPMODEL",),
                "preset_prompt": (preset_tags or ["Empty - Nothing"], {"default": preset_tags[1] if len(preset_tags) > 1 else (preset_tags[0] if preset_tags else "Empty - Nothing")}),
                "custom_prompt": ("STRING", {"default": "", "multiline": True}),
                "system_prompt": ("STRING", {"multiline": True, "default": ""}),
                "inference_mode": (["one by one", "images", "video"], {"default": "one by one"}),
                "max_frames": ("INT", {"default": 24, "min": 2, "max": 1024, "step": 1}),
                "max_size": ("INT", {"default": 256, "min": 128, "max": 16384, "step": 64}),
                "seed": ("INT", {"default": 0, "min": 0, "max": 0xffffffffffffffff, "step": 1}),
                "force_offload": ("BOOLEAN", {"default": True}),
            },
            "optional": {
                "parameters": ("LLAMACPPARAMS",),
                "images": ("IMAGE",),
                "queue_handler": (any_type, {}),
                # 可选的 Agent Skill 内容输入；不连接时不影响原有工作流。
                "skill_prompt": ("STRING", {"default": "", "multiline": True}),
            },
        }

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("output", "output_list")
    OUTPUT_IS_LIST = (False, True)
    FUNCTION = "process"
    CATEGORY = "llama-cpp-vlm"

    def process(self, llama_model, preset_prompt, custom_prompt, system_prompt, inference_mode,
                max_frames, max_size, seed, force_offload,
                parameters=None, images=None, queue_handler=None, skill_prompt=""):
        config = llama_model
        if LLAMA_CPP_STORAGE.llm is None or LLAMA_CPP_STORAGE.current_config != config:
            print("[llama-cpp_vlm] Model not loaded or config changed. Loading...")
            LLAMA_CPP_STORAGE.clean()
            LLAMA_CPP_STORAGE.load_model(config)

        default_parameters = {
            "max_tokens": DEFAULT_GENERATION_PARAMETERS["max_tokens"],
            "top_k": 40,
            "top_p": 0.92,
            "min_p": DEFAULT_GENERATION_PARAMETERS["min_p"],
            "temperature": 0.75,
            "repetition_penalty": 1.1,
            "presence_penalty": DEFAULT_GENERATION_PARAMETERS["presence_penalty"],
        }

        _parameters = _build_runtime_parameters(
            config=llama_model,
            custom_parameters=parameters,
            defaults=default_parameters,
        )

        # Thinking/reasoning 统一由 Llama-cpp Parameters 控制；未连接时默认关闭。
        reasoning_budget = _resolve_runtime_reasoning_budget(_parameters, default_enabled=False)

        video_input = inference_mode == "video"

        # 将原 system_prompt 与 Skill 指令合并。
        # 保留原有视频模式提示，并确保未连接 Skill 时行为与旧版本一致。
        base_system_prompt = (system_prompt or "").strip()
        skill_prompt = (skill_prompt or "").strip()
        prompt_parts = []
        if base_system_prompt:
            prompt_parts.append(base_system_prompt)
        if skill_prompt:
            prompt_parts.append("## Agent Skill Instructions\n" + skill_prompt)
        system_prompts = "\n\n".join(prompt_parts)
        if video_input:
            video_instruction = "请将输入的图片序列当做视频而不是静态帧序列。"
            system_prompts = (video_instruction + "\n\n" + system_prompts).strip()

        messages = []
        if system_prompts.strip():
            messages.append({"role": "system", "content": system_prompts})

        user_content = []
        if custom_prompt.strip() and "*" not in preset_prompt:
            user_content.append({"type": "text", "text": custom_prompt})
        else:
            template = preset_prompts[preset_prompt]
            media_type = "video" if video_input else "image"
            try:
                p = template.format(input=custom_prompt.strip(), media_type=media_type)
            except KeyError as e:
                missing = e.args[0]
                p = f"{template}\n\n{missing.capitalize()}: {custom_prompt.strip()}"
            user_content.append({"type": "text", "text": p})

        has_images = images is not None and (
            (isinstance(images, torch.Tensor) and images.numel() > 0) or
            (isinstance(images, list) and len(images) > 0)
        )

        out1 = ""
        out2 = []

        if not has_images:
            if user_content and isinstance(user_content, list) and len(user_content) == 1 and user_content[0]["type"] == "text":
                user_content = user_content[0]["text"]
            messages.append({"role": "user", "content": user_content})
            output = _create_chat_completion(
                messages=messages, seed=seed, reasoning_budget=reasoning_budget,
                parameters=_parameters
            )
            out1 = output['choices'][0]['message']['content'].removeprefix(": ").lstrip()
            out2 = [out1]
        else:
            if not hasattr(LLAMA_CPP_STORAGE.chat_handler, "mmproj_path") or LLAMA_CPP_STORAGE.chat_handler.mmproj_path is None:
                raise ValueError("Image input detected, but mmproj not loaded.")

            frames = images
            if video_input:
                indices = np.linspace(0, len(images) - 1, max_frames, dtype=int)
                frames = [images[i] for i in indices]

            use_native_video = False
            if video_input and hasattr(LLAMA_CPP_STORAGE.chat_handler, '_mtmd_tokenize'):
                try:
                    _ = LLAMA_CPP_STORAGE.chat_handler._mtmd_tokenize
                    use_native_video = True
                except Exception:
                    pass

            if use_native_video:
                np_frames = [comfy_tensor_to_np(f) for f in frames]
                try:
                    video_data_uri = frames_to_mp4_base64(np_frames, fps=2)
                    user_content.append({"type": "video_url", "video_url": {"url": video_data_uri}})
                    messages.append({"role": "user", "content": user_content})
                    output = _create_chat_completion(
                        messages=messages, seed=seed, reasoning_budget=reasoning_budget,
                        parameters=_parameters
                    )
                    out1 = output['choices'][0]['message']['content'].removeprefix(": ").lstrip()
                    out2 = [out1]
                except Exception as e:
                    print(f"[llama-cpp_vlm] Native video encoding failed: {e}. Falling back to image frames.")
                    use_native_video = False

            if not use_native_video:
                if inference_mode == "one by one":
                    tmp_list = []
                    base_user_content = [
                        {"type": "text", "text": user_content[0]["text"]},
                        {"type": "image_url", "image_url": {"url": ""}}
                    ]
                    messages.append({"role": "user", "content": base_user_content})
                    print(f"[llama-cpp_vlm] Start processing {len(frames)} images")

                    for i, image in enumerate(frames):
                        if mm.processing_interrupted():
                            raise mm.InterruptProcessingException()

                        data = image2base64(comfy_tensor_to_np(image))
                        current_content = messages[-1]["content"]

                        for item in current_content:
                            if item.get("type") == "image_url":
                                item["image_url"]["url"] = f"data:image/jpeg;base64,{data}"

                        output = _create_chat_completion(
                            messages=messages, seed=seed, reasoning_budget=reasoning_budget,
                            parameters=_parameters
                        )
                        text = output['choices'][0]['message']['content'].removeprefix(": ").lstrip()
                        out2.append(text)
                        if len(frames) > 1:
                            tmp_list.append(f"====== Image {i+1} ======")
                        tmp_list.append(text)

                        for item in current_content:
                            if item.get("type") == "image_url":
                                item["image_url"]["url"] = ""
                    out1 = "\n\n".join(tmp_list)
                else:
                    for image in frames:
                        if len(frames) > 1:
                            data = image2base64(scale_image(image, max_size))
                        else:
                            data = image2base64(comfy_tensor_to_np(image))
                        user_content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{data}"}})

                    messages.append({"role": "user", "content": user_content})
                    output = _create_chat_completion(
                        messages=messages, seed=seed, reasoning_budget=reasoning_budget,
                        parameters=_parameters
                    )
                    out1 = output['choices'][0]['message']['content'].removeprefix(": ").lstrip()
                    out2 = [out1]

        # 无论 reasoning 是否开启，最终输出都统一去除思考内容。
        out1 = clean_model_output(out1)
        out2 = [clean_model_output(s) for s in out2]

        if _should_offload_after_inference(llama_model, force_offload):
            LLAMA_CPP_STORAGE.clean()

        return (out1, out2)


class llama_cpp_text_enhancer:
    @classmethod
    def INPUT_TYPES(s):
        _refresh_prompt_presets()
        default_preset = (
            text_preset_tags[1] if len(text_preset_tags) > 1
            else (text_preset_tags[0] if text_preset_tags else "Empty - Nothing")
        )
        return {
            "required": {
                "llama_model": ("LLAMACPPMODEL",),
                "preset_prompt": (text_preset_tags or ["Empty - Nothing"], {"default": default_preset}),
                "custom_prompt": ("STRING", {"default": "", "multiline": True}),
                "system_prompt": ("STRING", {"multiline": True, "default": ""}),
                "seed": ("INT", {"default": 0, "min": 0, "max": 0xffffffffffffffff, "step": 1}),
                "force_offload": ("BOOLEAN", {"default": True}),
            },
            "optional": {
                "parameters": ("LLAMACPPARAMS",),
            },
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("output",)
    FUNCTION = "process"
    CATEGORY = "llama-cpp-vlm"

    def process(self, llama_model, preset_prompt, custom_prompt, system_prompt,
                seed, force_offload, parameters=None):
        _refresh_prompt_presets()
        config = llama_model
        if LLAMA_CPP_STORAGE.llm is None or LLAMA_CPP_STORAGE.current_config != config:
            print("[llama-cpp_vlm] Model not loaded or config changed. Loading...")
            LLAMA_CPP_STORAGE.clean()
            LLAMA_CPP_STORAGE.load_model(config)

        default_parameters = {
            "max_tokens": DEFAULT_GENERATION_PARAMETERS["max_tokens"],
            "top_k": 60,
            "top_p": 0.96,
            "min_p": 0.08,
            "temperature": 0.88,
            "repetition_penalty": 1.15,
            "presence_penalty": DEFAULT_GENERATION_PARAMETERS["presence_penalty"],
        }

        _parameters = _build_runtime_parameters(
            config=llama_model,
            custom_parameters=parameters,
            defaults=default_parameters,
        )

        reasoning_budget = _resolve_runtime_reasoning_budget(_parameters, default_enabled=False)

        final_system_prompt = system_prompt.strip()

        messages = []
        if final_system_prompt:
            messages.append({"role": "system", "content": final_system_prompt})

        if preset_prompt == "Empty - Nothing":
            user_content = custom_prompt.strip()
        else:
            template = text_preset_prompts[preset_prompt]
            try:
                user_content = template.format(input=custom_prompt.strip())
            except KeyError:
                user_content = f"{template}\n\nInput: <input>{custom_prompt.strip()}</input>"

        messages.append({"role": "user", "content": user_content})

        output = _create_chat_completion(
            messages=messages, seed=seed, reasoning_budget=reasoning_budget,
            parameters=_parameters
        )
        out_text = output['choices'][0]['message']['content'].removeprefix(": ").lstrip()

        # 无论 reasoning 是否开启，最终输出都统一去除思考内容。
        out_text = clean_model_output(out_text)

        if _should_offload_after_inference(llama_model, force_offload):
            LLAMA_CPP_STORAGE.clean()

        return (out_text,)


class llama_cpp_parameters:
    """
    Llama-cpp 运行时参数覆盖节点。

    未连接本节点时，thinking 默认关闭。
    连接本节点后，其字段覆盖模型 JSON / 节点默认生成参数；
    thinking/reasoning 参数直接映射到 llama-cpp-python 原生接口。
    """

    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "max_tokens": ("INT", {"default": 1024, "min": 0, "max": 327680, "step": 1}),
                "top_k": ("INT", {"default": 40, "min": 0, "max": 1000, "step": 1}),
                "top_p": ("FLOAT", {"default": 0.92, "min": 0.0, "max": 1.0, "step": 0.01}),
                "min_p": ("FLOAT", {"default": 0.05, "min": 0.0, "max": 1.0, "step": 0.01}),
                "temperature": ("FLOAT", {"default": 0.75, "min": 0.0, "max": 2.0, "step": 0.01}),
                "repetition_penalty": ("FLOAT", {"default": 1.1, "min": 0.0, "max": 10.0, "step": 0.01}),
                "presence_penalty": ("FLOAT", {"default": 0.0, "min": -2.0, "max": 2.0, "step": 0.01}),
                # Thinking control is exposed here because it is a per-request
                # generation policy, not a model-loading property.
                "enable_thinking": ("BOOLEAN", {"default": False}),
                "reasoning_budget": ("INT", {"default": 0, "min": -1, "max": 327680, "step": 1}),
                "preserve_thinking": ("BOOLEAN", {"default": False}),
            }
        }

    RETURN_TYPES = ("LLAMACPPARAMS",)
    RETURN_NAMES = ("parameters",)
    FUNCTION = "process"
    CATEGORY = "llama-cpp-vlm"

    def process(self, **kwargs):
        # 不在节点侧实现 reasoning sampler；直接把原生参数交给
        # llama-cpp-python.create_chat_completion()。
        return (dict(kwargs),)


class llama_cpp_unload_model:
    @classmethod
    def INPUT_TYPES(s):
        return {"required": {"any": (any_type,)}}
    RETURN_TYPES = (any_type,)
    RETURN_NAMES = ("any",)
    FUNCTION = "process"
    CATEGORY = "llama-cpp-vlm"

    def process(self, any):
        print("[llama-cpp_vlm] Unloading llama model...")
        LLAMA_CPP_STORAGE.clean()
        return (any,)


# ========== 辅助节点 ==========
class json_to_bbox:
    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "json": ("STRING", {"forceInput": True}),
                "mode": (["simple", "Qwen3-VL", "Qwen2.5-VL"], {"default": "simple"}),
                "label": ("STRING", {"default": "", "multiline": False}),
                "coord_scale": ("INT", {"default": 1000, "min": 1, "max": 10000, "step": 1}),
            },
            "optional": {"image": ("IMAGE",)},
        }
    RETURN_TYPES = ("BBOX", "IMAGE")
    RETURN_NAMES = ("bboxes", "image_list")
    OUTPUT_IS_LIST = (True, True)
    INPUT_IS_LIST = True
    FUNCTION = "process"
    CATEGORY = "llama-cpp-vlm"

    def process(self, json, mode, label, coord_scale, image=None):
        mode = mode[0]
        label = label[0]
        coord_scale = coord_scale[0] if isinstance(coord_scale, list) else coord_scale
        flat_images_list = []
        original_structure = []
        if image is not None:
            for img_batch in image:
                if img_batch.ndim == 3:
                    flat_images_list.append(img_batch.unsqueeze(0))
                    original_structure.append(1)
                else:
                    count = img_batch.shape[0]
                    original_structure.append(count)
                    for n in range(count):
                        flat_images_list.append(img_batch[n:n+1])
        total_images = len(flat_images_list)
        output_bboxes = []
        processed_flat_results = []
        for i, j in enumerate(json):
            bboxes = parse_json(j)
            if label != "":
                try:
                    bboxes = [item for item in bboxes if item["label"] == label]
                except Exception:
                    bboxes = [item for item in bboxes if item.get("text_content") == label]
            if total_images > 0:
                curr_idx = i if i < total_images else (total_images - 1)
                curr_img = flat_images_list[curr_idx]
                try:
                    res_img = draw_bbox(curr_img[0], bboxes, mode, coord_scale)
                    if res_img.ndim == 3:
                        res_img = res_img.unsqueeze(0)
                    elif res_img.ndim == 4 and res_img.shape[0] > 1:
                        res_img = res_img[0:1]
                    processed_flat_results.append(res_img)
                except Exception as e:
                    print(f"Error drawing on image {curr_idx}: {e}")
                    processed_flat_results.append(curr_img)
            if mode in ["Qwen3-VL", "Qwen2.5-VL"]:
                if total_images == 0:
                    raise ValueError("Image required for Qwen mode")
                curr_idx = i if i < total_images else (total_images - 1)
                bbox = qwen3bbox(flat_images_list[curr_idx][0], bboxes, coord_scale)
            else:
                bbox = [tuple(item["bbox_2d"]) for item in bboxes]
            output_bboxes.append(bbox)
        restructured_images_list = []
        cursor = 0
        for count in original_structure:
            chunk = processed_flat_results[cursor:cursor+count]
            if chunk:
                restructured_images_list.append(torch.cat(chunk, dim=0))
            cursor += count
        return (output_bboxes, restructured_images_list)


class SEG:
    def __init__(self, cropped_image, cropped_mask, confidence, crop_region, bbox, label, control_net_wrapper=None):
        self.cropped_image = cropped_image
        self.cropped_mask = cropped_mask
        self.confidence = confidence
        self.crop_region = crop_region
        self.bbox = bbox
        self.label = label
        self.control_net_wrapper = control_net_wrapper


class bbox_to_segs:
    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "bboxes": ("BBOX",),
                "image": ("IMAGE",),
                "dilation": ("INT", {"default": 10, "min": 0, "max": 200, "step": 1}),
                "feather": ("INT", {"default": 0, "min": 0, "max": 100, "step": 1}),
            }
        }
    RETURN_TYPES = ("SEGS",)
    FUNCTION = "process"
    CATEGORY = "llama-cpp-vlm"

    def process(self, bboxes, image, dilation, feather):
        _batch_size, height, width, _channels = image.shape
        mask_shape = (height, width)
        seg_list = []
        image_for_cropping = image[0]
        for bbox in bboxes:
            if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
                continue
            x1, y1, x2, y2 = map(int, bbox)
            x1_exp = x1 - dilation
            y1_exp = y1 - dilation
            x2_exp = x2 + dilation
            y2_exp = y2 + dilation
            crop_region = [x1_exp, y1_exp, x2_exp, y2_exp]
            crop_w = x2_exp - x1_exp
            crop_h = y2_exp - y1_exp
            if crop_h <= 0 or crop_w <= 0:
                continue
            local_mask_np = np.zeros((crop_h, crop_w), dtype=np.float32)
            local_x1 = dilation
            local_y1 = dilation
            local_x2 = local_x1 + (x2 - x1)
            local_y2 = local_y1 + (y2 - y1)
            local_mask_np[local_y1:local_y2, local_x1:local_x2] = 1.0
            if feather > 0:
                local_mask_np = gaussian_filter(local_mask_np, sigma=feather)
            cropped_mask_np = local_mask_np
            cropped_img_padded = torch.zeros((crop_h, crop_w, 3), dtype=image.dtype, device=image.device)
            src_x_start = max(0, x1_exp)
            src_y_start = max(0, y1_exp)
            src_x_end = min(width, x2_exp)
            src_y_end = min(height, y2_exp)
            dst_x_start = src_x_start - x1_exp
            dst_y_start = src_y_start - y1_exp
            dst_x_end = src_x_end - x1_exp
            dst_y_end = src_y_end - y1_exp
            if src_x_end > src_x_start and src_y_end > src_y_start:
                source_crop = image_for_cropping[src_y_start:src_y_end, src_x_start:src_x_end, :]
                cropped_img_padded[dst_y_start:dst_y_end, dst_x_start:dst_x_end, :] = source_crop
            cropped_image_tensor = cropped_img_padded.permute(2, 0, 1).unsqueeze(0)
            seg = SEG(
                cropped_image=cropped_image_tensor,
                cropped_mask=cropped_mask_np,
                confidence=np.array([0.9], dtype=np.float32),
                crop_region=crop_region,
                bbox=np.array(bbox, dtype=np.float32),
                label="bbox"
            )
            seg_list.append(seg)
        segs = (mask_shape, seg_list)
        return (segs,)


class bbox_to_mask:
    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "bboxes": ("BBOX",),
                "image": ("IMAGE",),
                "dilation": ("INT", {"default": 10, "min": 0, "max": 200, "step": 1}),
                "feather": ("INT", {"default": 0, "min": 0, "max": 100, "step": 1}),
            }
        }
    RETURN_TYPES = ("MASK",)
    RETURN_NAMES = ("mask",)
    FUNCTION = "process"
    CATEGORY = "llama-cpp-vlm"

    def process(self, bboxes, image, dilation, feather):
        masks = []
        _batch_size, height, width, _channels = image.shape
        mask_shape = (height, width)
        combined_full_mask = torch.zeros(mask_shape, dtype=torch.float32, device=image.device)
        for bbox in bboxes:
            if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
                continue
            x1, y1, x2, y2 = map(int, bbox)
            x1_exp = x1 - dilation
            y1_exp = y1 - dilation
            x2_exp = x2 + dilation
            y2_exp = y2 + dilation
            crop_w = x2_exp - x1_exp
            crop_h = y2_exp - y1_exp
            if crop_h <= 0 or crop_w <= 0:
                continue
            local_mask_np = np.zeros((crop_h, crop_w), dtype=np.float32)
            local_x1 = dilation
            local_y1 = dilation
            local_x2 = local_x1 + (x2 - x1)
            local_y2 = local_y1 + (y2 - y1)
            local_mask_np[local_y1:local_y2, local_x1:local_x2] = 1.0
            if feather > 0:
                local_mask_np = gaussian_filter(local_mask_np, sigma=feather)
            current_full_mask_np = np.zeros(mask_shape, dtype=np.float32)
            x1_c, y1_c = max(0, x1_exp), max(0, y1_exp)
            x2_c, y2_c = min(width, x2_exp), min(height, y2_exp)
            if x2_c > x1_c and y2_c > y1_c:
                current_full_mask_np[y1_c:y2_c, x1_c:x2_c] = 1.0
            if feather > 0:
                current_full_mask_np = gaussian_filter(current_full_mask_np, sigma=feather)
            current_full_mask_tensor = torch.from_numpy(current_full_mask_np).to(image.device)
            combined_full_mask = torch.maximum(combined_full_mask, current_full_mask_tensor)
        masks.append(combined_full_mask.unsqueeze(0))
        return (torch.cat(masks, dim=0),)


class bboxes_to_bbox:
    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "bboxes": ("BBOX",),
                "image_index": ("INT", {"default": 0, "min": 0, "max": 1000000, "step": 1}),
                "bbox_index": ("INT", {"default": 0, "min": -998, "max": 999, "step": 1}),
            }
        }
    RETURN_TYPES = ("BBOX",)
    RETURN_NAMES = ("bbox",)
    FUNCTION = "process"
    CATEGORY = "llama-cpp-vlm"

    def process(self, bboxes, image_index, bbox_index):
        if bbox_index != 999:
            return ([bboxes[image_index][bbox_index]],)
        return (bboxes[image_index],)


class parse_json_node:
    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {"input": ("STRING", {"forceInput": True})},
            "optional": {"key": ("STRING",), "default": ("STRING",)},
        }
    RETURN_TYPES = (any_type, "STRING", "INT", "FLOAT", "BOOLEAN")
    RETURN_NAMES = ("any", "string", "int", "float", "boolean")
    FUNCTION = "process"
    CATEGORY = "llama-cpp-vlm"

    def process(self, input, key=None, default=None):
        if isinstance(input, str):
            input = [input]
        result = {"any": [], "string": [], "int": [], "float": [], "boolean": []}
        for i, json_str in enumerate(input):
            val = ""
            if key is not None and key != "":
                val = get_nested_value(json_str.strip().removeprefix("```json").removesuffix("```"), key, default)
            else:
                raise ValueError("Key cannot be empty!")
            result["any"].append(val)
            try: result["string"].append(str(val))
            except Exception: result["string"].append(val)
            try: result["int"].append(int(val))
            except Exception: result["int"].append(val)
            try: result["float"].append(float(val))
            except Exception: result["float"].append(val)
            try: result["boolean"].append(val.lower() == "true")
            except Exception: result["boolean"].append(val)
        if len(result["any"]) == 1:
            result = {k: v[0] for k, v in result.items()}
        return (result["any"], result["string"], result["int"], result["float"], result["boolean"])


def get_nested_value(data, dotted_key, default=None):
    keys = dotted_key.split('.')
    for key in keys:
        if isinstance(data, str):
            data = json.loads(data)
        if isinstance(data, dict) and key in data:
            data = data[key]
        else:
            return default
    return data


class remove_code_block:
    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {"input": ("STRING", {"forceInput": True})},
            "optional": {"label": ("STRING",)},
        }
    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("output",)
    FUNCTION = "process"
    CATEGORY = "llama-cpp-vlm"

    def process(self, input, label):
        if isinstance(input, str):
            input = [input]
        output = []
        for value in input:
            output.append(value.strip().removeprefix(f"```{label}").removesuffix("```"))
        if len(output) == 1:
            return (output[0],)
        return (output,)


class PromptEnhancerPreset:
    @classmethod
    def INPUT_TYPES(s):
        _refresh_prompt_presets()
        # 动态读取 config/prompt_presets.json 与 config/prompt_presets_user.json。
        # 同名用户预设覆盖默认预设；新增用户预设也会出现在下拉菜单。
        preset_names = list(preset_map.keys()) or ["Empty - Nothing"]
        return {
            "required": {
                "preset": (preset_names,),
            }
        }
    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("system_prompt",)
    FUNCTION = "main"
    CATEGORY = "llama-cpp-vlm"

    def main(self, preset):
        _refresh_prompt_presets()
        if preset not in preset_map:
            if not preset_map and preset == "Empty - Nothing":
                return ("",)
            raise ValueError(f'Unknown preset: "{preset}"')
        return (preset_map[preset],)


# ============================================================
# Local Agent Skill Loader
# ============================================================
# 扫描插件目录/skills 下的所有 Markdown 文件（递归）。
# references 目录中的 Markdown 仅作为参考资料，不作为独立 Skill。
SKILLS_DIR = os.path.join(NODE_DIR, "skills")


def _is_inside_directory(parent, child):
    """判断 child 是否位于 parent 内（包含 parent 本身）。"""
    try:
        return os.path.commonpath([os.path.realpath(parent), os.path.realpath(child)]) == os.path.realpath(parent)
    except (ValueError, OSError):
        return False


def _scan_local_skills():
    """递归扫描 skills 下的 .md 文件，返回相对路径作为下拉菜单选项。

    示例：
        skills/image_prompt.md                 -> image_prompt.md
        skills/photo/image_prompt.md           -> photo/image_prompt.md
        skills/photography/SKILL.md            -> photography/SKILL.md

    任何名为 references 的目录均跳过，避免将参考文档误识别为 Skill。
    """
    skills = []
    try:
        if not os.path.isdir(SKILLS_DIR):
            return ["None"]

        root = os.path.realpath(SKILLS_DIR)
        for current_dir, dirnames, filenames in os.walk(root, followlinks=False):
            # 不进入 references、隐藏目录及符号链接目录。
            dirnames[:] = sorted(
                [d for d in dirnames
                 if d.casefold() != "references"
                 and not d.startswith(".")
                 and not os.path.islink(os.path.join(current_dir, d))],
                key=str.casefold,
            )

            for filename in filenames:
                if filename.startswith(".") or not filename.lower().endswith(".md"):
                    continue
                full_path = os.path.join(current_dir, filename)
                if os.path.islink(full_path) or not os.path.isfile(full_path):
                    continue
                if not _is_inside_directory(root, full_path):
                    continue
                relative_path = os.path.relpath(full_path, root).replace(os.sep, "/")
                skills.append(relative_path)

    except OSError as exc:
        print(f"[llama-cpp-vlm] Cannot scan skills directory: {exc}")

    return ["None"] + sorted(set(skills), key=str.casefold)


class LocalSkillLoader:
    """从 skills 目录递归选择一个 Markdown Skill，并可选加载其 references 文件。

    下拉菜单中的值是相对于 skills 根目录的 Markdown 文件路径。
    references 路径相对于所选 Markdown 文件所在目录，例如：
        references/visual_rules.md
        references/camera_terms.md

    因此既支持传统的 <skill-name>/SKILL.md 结构，也支持直接放在
    skills 根目录或任意子目录中的 .md 文件。
    """

    MAX_SKILL_BYTES = 1 * 1024 * 1024
    MAX_REFERENCE_FILE_BYTES = 2 * 1024 * 1024
    MAX_TOTAL_REFERENCE_BYTES = 8 * 1024 * 1024

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "skill": (_scan_local_skills(),),
            },
            "optional": {
                "reference_files": ("STRING", {
                    "default": "",
                    "multiline": True,
                    "placeholder": "相对于所选 md 文件目录的路径，每行一个，例如：references/visual_rules.md",
                }),
            },
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("skill_prompt",)
    FUNCTION = "load_skill"
    CATEGORY = "llama-cpp-vlm/Skills"

    @staticmethod
    def _read_utf8_text(file_path, max_bytes):
        file_size = os.path.getsize(file_path)
        if file_size > max_bytes:
            raise ValueError(
                f"File is too large ({file_size} bytes; limit is {max_bytes} bytes): {file_path}"
            )
        try:
            with open(file_path, "r", encoding="utf-8-sig") as f:
                return f.read().strip()
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"Cannot decode {file_path}. Please save it as UTF-8."
            ) from exc

    @staticmethod
    def _parse_reference_paths(reference_files):
        if not reference_files:
            return []
        raw_items = reference_files.replace(",", "\n").splitlines()
        paths = []
        seen = set()
        for item in raw_items:
            item = item.strip().strip('"').strip("'")
            if not item or item.startswith("#"):
                continue
            normalized = item.replace("\\", "/")
            if normalized not in seen:
                seen.add(normalized)
                paths.append(normalized)
        return paths

    def load_skill(self, skill, reference_files=""):
        if not skill or skill == "None":
            if reference_files and reference_files.strip():
                raise ValueError("Please select a Skill before loading reference files.")
            return ("",)

        # skill 是下拉菜单提供的相对路径；拒绝绝对路径和目录穿越。
        relative_skill_path = skill.replace("\\", "/")
        if os.path.isabs(relative_skill_path) or ".." in relative_skill_path.split("/"):
            raise ValueError(f"Invalid Skill path: {skill!r}")

        root = os.path.realpath(SKILLS_DIR)
        skill_file = os.path.realpath(os.path.join(root, *relative_skill_path.split("/")))
        if not _is_inside_directory(root, skill_file):
            raise ValueError(f"Skill path is outside the skills directory: {skill!r}")
        if not os.path.isfile(skill_file) or not skill_file.lower().endswith(".md"):
            raise FileNotFoundError(f"Skill Markdown file does not exist: {skill_file}")

        content = self._read_utf8_text(skill_file, self.MAX_SKILL_BYTES)
        if not content:
            raise ValueError(f"Skill file is empty: {skill_file}")

        prompt_parts = [
            f"<!-- Local Skill: {relative_skill_path} -->\n\n{content}"
        ]
        skill_dir = os.path.dirname(skill_file)
        requested_paths = self._parse_reference_paths(reference_files)
        total_reference_bytes = 0
        loaded_references = []

        for relative_path in requested_paths:
            # 参考资料路径相对于当前 Skill Markdown 文件所在目录。
            if os.path.isabs(relative_path):
                raise ValueError(
                    f"Reference path must be relative to the selected Skill file: {relative_path}"
                )
            if ".." in relative_path.replace("\\", "/").split("/"):
                raise ValueError(f"Reference path traversal is not allowed: {relative_path}")

            candidate = os.path.realpath(
                os.path.join(skill_dir, *relative_path.replace("\\", "/").split("/"))
            )
            if not _is_inside_directory(skill_dir, candidate):
                raise ValueError(f"Reference path is outside the Skill directory: {relative_path}")
            if not os.path.isfile(candidate):
                raise FileNotFoundError(f"Reference file does not exist: {relative_path}")
            if not candidate.lower().endswith((".md", ".txt", ".rst")):
                raise ValueError(f"Unsupported reference file type: {relative_path}")

            file_size = os.path.getsize(candidate)
            total_reference_bytes += file_size
            if total_reference_bytes > self.MAX_TOTAL_REFERENCE_BYTES:
                raise ValueError(
                    "Total reference files exceed the 8 MiB limit. Load fewer or smaller files."
                )

            reference_content = self._read_utf8_text(
                candidate, self.MAX_REFERENCE_FILE_BYTES
            )
            if not reference_content:
                print(f"[llama-cpp-vlm] Skipping empty reference: {relative_path}")
                continue

            loaded_references.append(relative_path)
            prompt_parts.append(
                f"\n\n---\n## Reference: {relative_path}\n\n{reference_content}"
            )

        if loaded_references:
            print(
                f"[llama-cpp-vlm] Loaded Skill '{relative_skill_path}' with references: "
                + ", ".join(loaded_references)
            )
        else:
            print(f"[llama-cpp-vlm] Loaded Skill: {relative_skill_path} (no references selected)")

        return ("".join(prompt_parts),)


NODE_CLASS_MAPPINGS = {
    "llama_cpp_model_loader": llama_cpp_model_loader,
    "llama_cpp_instruct_adv": llama_cpp_instruct_adv,
    "llama_cpp_text_enhancer": llama_cpp_text_enhancer,
    "llama_cpp_parameters": llama_cpp_parameters,
    "llama_cpp_unload_model": llama_cpp_unload_model,
    "json_to_bbox": json_to_bbox,
    "bbox_to_segs": bbox_to_segs,
    "bbox_to_mask": bbox_to_mask,
    "bboxes_to_bbox": bboxes_to_bbox,
    "parse_json_node": parse_json_node,
    "remove_code_block": remove_code_block,
    "PromptEnhancerPreset": PromptEnhancerPreset,
    "LocalSkillLoader": LocalSkillLoader,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "llama_cpp_model_loader": "Llama-cpp Model Loader",
    "llama_cpp_instruct_adv": "Llama-cpp Instruct (Image/Video)",
    "llama_cpp_text_enhancer": "Llama-cpp Text Enhancer (Pure Text)",
    "llama_cpp_parameters": "Llama-cpp Parameters",
    "llama_cpp_unload_model": "Llama-cpp Unload Model",
    "json_to_bbox": "JSON to BBoxes",
    "bbox_to_segs": "BBoxes to SEGS",
    "bbox_to_mask": "BBoxes to MASK",
    "bboxes_to_bbox": "BBoxes to BBox",
    "parse_json_node": "Parse JSON",
    "remove_code_block": "Unpack Code Block",
    "PromptEnhancerPreset": "Prompt Enhancer Preset",
    "LocalSkillLoader": "Local Skill Loader",
}
