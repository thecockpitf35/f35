# -*- coding: utf-8 -*-
"""
Comment-Preserving and Structure-Preserving Configuration Manager for Aviator System.
Reads and writes config_enhanced.yaml while preserving:
1. Header banners and inline comments (# ...)
2. Column alignment of inline comments
3. Visual section dividers and blank lines
4. Original structural key order (prevents alphabetical sorting)
"""

import os
import re
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    import yaml
except ImportError:
    class _SimpleYamlFallback:
        @staticmethod
        def safe_load(f_or_s):
            content = f_or_s.read() if hasattr(f_or_s, "read") else str(f_or_s)
            try:
                return json.loads(content)
            except Exception:
                lines = [line.rstrip() for line in content.splitlines() if line.strip() and not line.strip().startswith("#")]
                root = {}
                stack = [(-1, root)]
                for line in lines:
                    indent = len(line) - len(line.lstrip())
                    stmt = line.split("#")[0].strip()
                    if not stmt:
                        continue
                    while len(stack) > 1 and stack[-1][0] >= indent:
                        stack.pop()
                    curr = stack[-1][1]
                    if ":" in stmt:
                        k, v = stmt.split(":", 1)
                        k, v = k.strip(), v.strip()
                        if not v:
                            new_d = {}
                            curr[k] = new_d
                            stack.append((indent, new_d))
                        else:
                            if v.startswith("[") and v.endswith("]"):
                                try:
                                    val = json.loads(v)
                                except Exception:
                                    val = [item.strip().strip("\"'") for item in v[1:-1].split(",") if item.strip()]
                            elif v.lower() == "true": val = True
                            elif v.lower() == "false": val = False
                            elif v.lower() in ("null", "~", "none"): val = None
                            elif v.isdigit() or (v.startswith("-") and v[1:].isdigit()): val = int(v)
                            else:
                                try: val = float(v)
                                except ValueError: val = v.strip("\"'")
                            curr[k] = val
                return root
        @staticmethod
        def safe_dump(data, f, default_flow_style=False):
            json.dump(data, f, indent=2)
    yaml = _SimpleYamlFallback()

def load_yaml(filepath_or_content: Any) -> dict:
    """Safely loads YAML configuration using either pyyaml or built-in parser."""
    if isinstance(filepath_or_content, str) and os.path.exists(filepath_or_content):
        with open(filepath_or_content, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return yaml.safe_load(filepath_or_content) or {}

logger = logging.getLogger("config_manager")

CONFIG_FILE = "config_enhanced.yaml"


def format_yaml_value(val: Any) -> str:
    """Formats a Python scalar/list value into standard YAML representation."""
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, list):
        # Format as inline YAML array [a, b, c]
        formatted_items = []
        for item in val:
            if isinstance(item, str):
                formatted_items.append(f'"{item}"' if any(c in item for c in " :#,[]{}") else item)
            elif isinstance(item, bool):
                formatted_items.append("true" if item else "false")
            else:
                formatted_items.append(str(item))
        return f"[{', '.join(formatted_items)}]"
    if isinstance(val, str):
        if val == "":
            return '""'
        if any(c in val for c in ":#{}[]|>&*!%@`,'\" \t\n") or val.lower() in ("true", "false", "null", "none", "~"):
            escaped = val.replace('"', '\\"')
            return f'"{escaped}"'
        return val
    return str(val)


def preserve_update_yaml(original_text: str, updates: Dict[str, Any]) -> str:
    """
    Surgically updates scalar and list values in original_text while preserving
    all comments, column alignments, blank lines, section headers, and key ordering.
    """
    lines = original_text.splitlines()
    output_lines = []
    
    flat_updates = {}
    
    def _flatten(d: dict, prefix: tuple):
        for k, v in d.items():
            path = prefix + (k,)
            if isinstance(v, dict) and v:
                _flatten(v, path)
            else:
                flat_updates[path] = v

    _flatten(updates, ())

    section_stack: List[Tuple[int, str]] = []  # (indent_level, key_name)
    
    for line in lines:
        stripped = line.strip()
        
        # Preserve empty lines and full comment lines exactly
        if not stripped or stripped.startswith("#"):
            output_lines.append(line)
            continue
        
        # Calculate indentation
        indent = len(line) - len(line.lstrip())
        
        # Pop sections that are at the same or deeper indent
        while section_stack and section_stack[-1][0] >= indent:
            section_stack.pop()
            
        # Parse inline comment if present
        comment_part = ""
        code_part = line
        comment_start_idx = -1
        in_quote = False
        quote_char = ""
        for i, char in enumerate(line):
            if char in ('"', "'"):
                if not in_quote:
                    in_quote = True
                    quote_char = char
                elif quote_char == char and (i == 0 or line[i-1] != "\\"):
                    in_quote = False
            elif char == "#" and not in_quote:
                code_part = line[:i]
                comment_part = line[i:]
                comment_start_idx = i
                break

        # Check if code_part has key: value
        if ":" in code_part:
            key_part, val_part = code_part.split(":", 1)
            key_name = key_part.strip()
            val_stripped = val_part.strip()
            
            curr_path = tuple(s[1] for s in section_stack) + (key_name,)
            
            if not val_stripped:
                # This is a section header (e.g. "bot:", "strategy:")
                section_stack.append((indent, key_name))
                output_lines.append(line)
            else:
                # This is a key-value line
                if curr_path in flat_updates:
                    new_val = flat_updates[curr_path]
                    new_val_str = format_yaml_value(new_val)
                    leading_ws = " " * indent
                    new_code_part = f"{leading_ws}{key_name}: {new_val_str}"
                    
                    if comment_part:
                        # Re-align comment at original column if space permits, or 1 space minimum
                        pad_spaces = max(1, comment_start_idx - len(new_code_part))
                        output_lines.append(f"{new_code_part}{' ' * pad_spaces}{comment_part}")
                    else:
                        output_lines.append(new_code_part)
                else:
                    output_lines.append(line)
        else:
            output_lines.append(line)
            
    return "\n".join(output_lines) + ("\n" if original_text.endswith("\n") else "")


def update_config_file_preserving_format(filepath: str, new_config: dict) -> bool:
    """
    Updates the YAML configuration file in place while preserving all comments,
    docstrings, indentation, and key layout.
    """
    try:
        if os.path.exists(filepath):
            with open(filepath, "r", encoding="utf-8") as f:
                original_content = f.read()
            updated_content = preserve_update_yaml(original_content, new_config)
        else:
            lines = [
                "# =============================================================================",
                "#  ARMAGEDDON SUPREME v15.2 - CONFIGURATION",
                "# ============================================================================="
            ]
            for k, v in new_config.items():
                if isinstance(v, dict):
                    lines.append(f"\n{k}:")
                    for sub_k, sub_v in v.items():
                        lines.append(f"  {sub_k}: {format_yaml_value(sub_v)}")
                else:
                    lines.append(f"{k}: {format_yaml_value(v)}")
            updated_content = "\n".join(lines) + "\n"
            
        temp_path = f"{filepath}.{os.getpid()}_{time.time_ns()}.tmp"
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(updated_content)
        
        replaced = False
        for attempt in range(10):
            try:
                os.replace(temp_path, filepath)
                replaced = True
                break
            except (PermissionError, OSError):
                time.sleep(0.04 * (1.5 ** attempt))
        
        if not replaced:
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(updated_content)
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass

        logger.info(f"💾 Preserved YAML formatting and successfully saved config to {filepath}")
        return True
    except Exception as e:
        logger.error(f"❌ Failed to save formatted config: {e}")
        return False
