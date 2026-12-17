"""Frozen revision-1 execution contracts shared by server and node.

Enabling a profile admits requests; it does not verify a real tool or log it in.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class ExecutionProfile:
    id: str
    revision: str
    execution_mode: str
    max_output_bytes: int
    max_pixels: int
    max_dimension: int
    executor_control: str
    seed_semantics: str
    reference_semantics: str

    def codex_image_options_contract(self) -> dict:
        return {
            'schema_version': '1',
            'quality': {'values': ['auto'], 'semantics': 'unsupported_values_normalized_to_auto'},
            'output_format': {'values': [], 'semantics': 'native_default_original_artifact'},
            'input_fidelity': {'values': [], 'semantics': 'gpt_image_2_default_high'},
            'transparent_background': {'values': [False, True], 'semantics':
                '0.163.0 native argument; 0.157.1 requested true normalizes to CLI default auto'},
            'references': {'max_count': 5, 'semantics': self.reference_semantics},
        }

    def image_options_contract(self) -> dict:
        # Keep the revision-1 surface readable by clients predating opt-in.
        return {
            'schema_version': '1',
            'quality': {'values': ['auto'], 'semantics': 'unspecified_only'},
            'output_format': {'values': ['png'] if self.id == 'alchemy-exact-image' else ['png', 'jpeg'],
                              'semantics': 'original_artifact_postcondition'},
            'input_fidelity': {'values': [], 'semantics': 'omitted_only'},
            'references': {'max_count': (0 if self.execution_mode == 'manual' else
                                         1 if self.id == 'alchemy-exact-image' else 8),
                           'semantics': self.reference_semantics},
        }

    def parameter_contract(self) -> dict:
        """Admission/validation semantics, never a claim of model capability."""
        return {
            'schema_version': '1',
            'accepted_parameters': ['width', 'height', 'seed', 'image_options'] + (['codex_adapter'] if self.id == 'codex-image' else []),
            **({'codex_adapter': {'values': ['codex_cli_imagegen_v1'],
                'image_options_contract': self.codex_image_options_contract()},
                'default_contract': 'legacy_unmarked',
                'adapter_opt_in': 'parameters.codex_adapter'} if self.id == 'codex-image' else {}),
            'required_parameters': ['width', 'height'] if self.id in {'midjourney-manual', 'alchemy-exact-image'} else [],
            **({'native_sizes': ['864x1536'], 'max_reference_count': 1,
                'executor_kind': 'openai_images_api'} if self.id == 'alchemy-exact-image' else {}),
            'dimension_semantics': ('original_dimensions_recorded'
                                    if self.id == 'codex-image' else 'exact_output_match'),
            'executor_control': self.executor_control,
            'seed_semantics': self.seed_semantics,
            'reference_semantics': self.reference_semantics,
            # Codex ImageGen normalizes these source-provider controls to the
            # native tool/model default rather than claiming a CLI argument.
            'unsupported_parameters': ['quality', 'output_format', 'input_fidelity'],
            'adapter_id': 'codex_cli_imagegen_v1' if self.id == 'codex-image' else None,
            'normalization': ({
                'quality': 'auto', 'size': 'auto', 'dimensions': 'auto',
                'aspect_ratio': 'auto', 'seed': 'omitted',
                'output_format': 'native_default', 'output_compression': 'native_default',
                'input_fidelity': 'gpt_image_2_default_high',
                'count': 'one_image_per_task_unit', 'provider_hint': 'configured_profile',
                'transparent_background': {
                    '0.163.0': 'native_tool_argument',
                    '0.157.1': 'codex_cli_default_auto',
                },
                'references': 'explicit_referenced_image_paths_max_5',
            } if self.id == 'codex-image' else {}),
        }


_PROFILES = {
    'fake-image': ExecutionProfile('fake-image', '1', 'automatic', 1_048_576, 1_048_576, 1024,
        'deterministic_fixture', 'accepted_not_applied', 'identity_bound_not_conditioning'),
    'codex-image': ExecutionProfile('codex-image', '1', 'automatic', 16_777_216, 40_000_000, 40_000,
        'text_instruction_only', 'text_instruction_only', 'local_image_input_unverified'),
    'alchemy-exact-image': ExecutionProfile('alchemy-exact-image', '1', 'automatic',
        16_777_216, 40_000_000, 40_000, 'provider_native_size', 'not_supported', 'zero_or_one_reference'),
    'midjourney-manual': ExecutionProfile('midjourney-manual', '1', 'manual', 16_777_216, 40_000_000, 40_000_000,
        'manual_user_selected', 'manual_user_selected', 'not_supported'),
}
MAX_PROFILE_OUTPUT_BYTES = 16_777_216


def get_profile(profile_id: str) -> ExecutionProfile:
    if not isinstance(profile_id, str) or profile_id not in _PROFILES:
        raise ValueError('Unknown execution profile')
    return _PROFILES[profile_id]


def enabled_profile_ids(values):
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError('enabled_profiles must be a nonempty list of distinct profile IDs')
    if any(not isinstance(value, str) for value in values) or len(set(values)) != len(values):
        raise ValueError('enabled_profiles must be a nonempty list of distinct profile IDs')
    return tuple(get_profile(value).id for value in values)
