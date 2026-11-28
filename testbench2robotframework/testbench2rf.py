from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Final
from uuid import uuid4

from robot.parsing.lexer.tokens import Token
from robot.parsing.model.blocks import (
    End,
    File,
    Keyword,
    KeywordSection,
    SettingSection,
    TestCase,
    TestCaseSection,
    VariableSection,
)
from robot.parsing.model.statements import (
    Comment,
    EmptyLine,
    LibraryImport,
    Metadata,
    ResourceImport,
    SectionHeader,
    Setup,
    Statement,
    Teardown,
    TestCaseName,
    Variable,
    VariablesImport,
)
from robot.parsing.model.statements import (
    KeywordCall as RFKeywordCall,
)
from robot.parsing.model.statements import (
    Tags as RFTags,
)
from robot.version import get_full_version

from testbench2robotframework.utils import interpolate_metadata_value, robot_tag_from_udf

try:
    from robot.parsing.model.statements import TestTags
except ImportError:
    from robot.parsing.model.statements import ForceTags as TestTags

from .attachments import attachments_export, variable_value
from .config import CompoundKeywordLogging, Configuration
from .json_reader import TestCaseSet
from .log import logger
from .model import (
    DataTypeSummary,
    KeywordDetails,
    KeywordType,
    ParameterEvaluationType,
    ParameterSummary,
    RepresentativeType,
    SequencePhase,
    TestCaseDetails,
    TestThemeNode,
    UDFType,
    UserDefinedField,
)
from .model import (
    KeywordCall as TBKeywordCall,
)
from .utils import PathResolver

try:
    from robot.parsing.model.blocks import Group
    from robot.parsing.model.statements import GroupHeader
except ImportError:
    Group = None

SEPARATOR = "    "
# Named groups a 'library-regex' or 'resource-regex' may use to mark the part of
# a TestBench subdivision path that is the library or resource name. Checked in
# this order, so the first one present in a pattern wins.
SUPPORTED_NAME_GROUPS: Final[tuple[str, ...]] = ("resourceName", "libraryName", "name")
ROBOT_PATH_SEPARATOR = "/"
RELATIVE_RESOURCE_INDICATOR = r"^{root}"
SECTION_SEPARATOR = [EmptyLine.from_params()] * 2
LINE_SEPARATOR = [EmptyLine.from_params()]
# Attachment representatives are exported to 'attachments/representatives/DT-<key>/'
# of the report. The generated call addresses them through the variable named by
# 'attachments-variable', which has to point to the report's attachments directory
# when the suites are run - see 'attachments.py' for how that is arranged.
REPRESENTATIVES_DIR = "representatives"
UNKNOWN_IMPORT_TYPE = str(uuid4())
LIBRARY_IMPORT_TYPE = str(uuid4())
RESOURCE_IMPORT_TYPE = str(uuid4())


def escape_consecutive_spaces(name: str) -> str:
    """Makes a name with consecutive spaces survive Robot Framework parsing.

    Two adjacent spaces act as a cell separator, so 'Expand  Panel' as a GROUP
    name parses as two arguments and fails at runtime (issue #17). In a run of
    spaces every space after the first is written as the Robot escape sequence
    backslash-space, which resolves back to a plain space when the suite runs:
    'Login  admin' becomes 'Login \\ admin' and displays as 'Login  admin'.
    """
    return re.sub(" ( +)", lambda match: " " + "\\ " * len(match.group(1)), name)


def get_matched_name(match: re.Match) -> str:
    """The library or resource name a subdivision pattern matched.

    A named group out of 'SUPPORTED_NAME_GROUPS' always wins - that is the
    explicit way to say which part is the name, and it works with any number of
    capture groups. Without such a group the pattern has exactly one capture
    group (enforced by '_validate_regex_pattern'), so group 1 is the name.
    """
    for group_name in SUPPORTED_NAME_GROUPS:
        if group_name in match.re.groupindex and match.group(group_name) is not None:
            return str(match.group(group_name)).strip()
    return str(match.group(1)).strip()


@dataclass
class RFKeywordCallInformation:
    name: str
    cbv_parameters: dict[str, str]
    cbr_parameters: dict[str, str]
    indent: int
    sequence_phase: SequencePhase
    is_atomic: bool
    import_prefix: str | None = None


class RfTestCase:
    def __init__(self, test_case_details: TestCaseDetails, config: Configuration) -> None:
        self.test_case_details: TestCaseDetails = test_case_details
        self.uid: str = test_case_details.uniqueID
        self.rf_keyword_call_information: list[RFKeywordCallInformation] = []
        self.used_imports: dict[str, set[str]] = {}
        self.config = config

        # Validate and compile regex patterns
        for pattern in config.library_regex:
            self._validate_regex_pattern(pattern, "library")
        for pattern in config.resource_regex:
            self._validate_regex_pattern(pattern, "resource")
        self._validate_marker_pattern(config.resource_directory_regex, "resource-directory-regex")

        self.lib_pattern_list = [
            re.compile(pattern, re.IGNORECASE) for pattern in config.library_regex
        ]
        self.res_pattern_list = [
            re.compile(pattern, re.IGNORECASE) for pattern in config.resource_regex
        ]

        self.steps_by_id: dict[str, TBKeywordCall] = {
            step.sequenceID: step for step in test_case_details.testSequence
        }
        for keyword in test_case_details.testSequence:
            self._get_keyword_call(keyword)
        self.rf_tags = self._get_tags(test_case_details)
        self.setup_keyword: Keyword | None = None
        self.teardown_keyword: Keyword | None = None
        # TODO description

    @property
    def uses_attachments_variable(self) -> bool:
        """Whether a keyword call of this test case refers to the attachments variable.

        True for attachment representatives resolved by 'parameter_value', and for
        values that name the variable themselves - the platform's XmlGenerator, for
        one, injects calls with '${ITB_ATTACHMENTS_DIR}/advancedContent/...'.
        """
        if not self.config.attachments_variable:
            return False
        marker = f"${{{self.config.attachments_variable}}}"
        return any(
            marker in value
            for call in self.rf_keyword_call_information
            for value in (*call.cbv_parameters.values(), *call.cbr_parameters.values())
        )

    @staticmethod
    def _validate_regex_pattern(pattern: str, pattern_type: str) -> None:
        """Validates that a subdivision pattern says which part is the name.

        See 'SUPPORTED_NAME_GROUPS' and 'get_matched_name' for the two accepted
        ways of doing that.

        Args:
            pattern: The regex pattern to validate
            pattern_type: Type description for error messages (e.g., "library" or "resource")

        Raises:
            ValueError: If pattern doesn't meet requirements
        """
        try:
            compiled = re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            raise ValueError(f"Invalid {pattern_type} regex pattern '{pattern}': {e}") from e

        if set(compiled.groupindex) & set(SUPPORTED_NAME_GROUPS):
            return
        if compiled.groups == 1:
            return
        raise ValueError(
            f"{pattern_type.capitalize()} regex pattern '{pattern}' does not tell which part is "
            f"the name. Use a named group - one of {', '.join(SUPPORTED_NAME_GROUPS)} - "
            f"e.g. '(?P<{SUPPORTED_NAME_GROUPS[0]}>...)', or exactly one capture group. "
            f"The pattern has {compiled.groups} capture groups and none of the supported names."
        )

    @staticmethod
    def _validate_marker_pattern(pattern: str, option_name: str) -> None:
        """Validates a pure marker pattern such as 'resource-directory-regex'.

        Marker patterns only locate a path segment - they need no capture
        groups, so the only requirement is that the expression compiles. A
        broken pattern would otherwise surface as a raw re.error in the middle
        of the generation.
        """
        try:
            re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            raise ValueError(f"Invalid regex in '{option_name}': '{pattern}': {e}") from e

    @staticmethod
    def _get_tags(test_case_details: TestCaseDetails) -> list[str]:
        tags = [tag.name for tag in test_case_details.spec.tags]
        tags.extend(
            [tag for udf in test_case_details.spec.udfs if (tag := robot_tag_from_udf(udf))]
        )
        return tags

    @staticmethod
    def _get_udf_tags(user_defined_fields: list[UserDefinedField]) -> list[str]:
        udfs = []
        for udf in user_defined_fields:
            if udf.udfType in [UDFType.Enumeration, UDFType.String] and udf.value:
                udfs.append(f"{udf.name}:{udf.value}")
            elif udf.udfType == UDFType.Boolean and udf.value.lower() == "true":
                udfs.append(udf.name)
        return udfs

    def _get_keyword_call(self, test_step: TBKeywordCall) -> None:
        indent = len(test_step.numbering.split("."))
        if test_step.spec.keywordType == KeywordType.Textual:
            self.rf_keyword_call_information.append(
                RFKeywordCallInformation(
                    name=f"# {test_step.spec.name}",
                    cbv_parameters={},
                    cbr_parameters={},
                    indent=indent,
                    import_prefix=None,
                    sequence_phase=test_step.spec.sequencePhase,
                    is_atomic=True,
                )
            )
            return
        cbv_params = self._get_params_by_use_type(test_step, ParameterEvaluationType.CallByValue)
        cbr_params = self._get_params_by_use_type(
            test_step,
            ParameterEvaluationType.CallByReference,
            ParameterEvaluationType.CallByReferenceMandatory,
        )
        if test_step.spec.keywordType == KeywordType.Compound:
            self._append_compound_ia(cbr_params, cbv_params, indent, test_step)
        elif test_step.spec.keywordType == KeywordType.Atomic:
            keyword_details: KeywordDetails | None = next(
                filter(
                    lambda keyword: keyword.key == test_step.spec.keywordKey,
                    self.test_case_details.keywords,
                ),
                None,
            )
            # Without a matching keyword there is no path; the name still is the
            # best guess for the import, and it must not stay unbound.
            keyword_path = keyword_details.path if keyword_details else test_step.spec.name
            self._append_atomic_ia(
                cbr_params, cbv_params, indent, test_step, keyword_path
            )  # TODO: Else für textuelle Interaktionen

    def _append_atomic_ia(
        self,
        cbr_params: dict[str, str],
        cbv_params: dict[str, str],
        indent: int,
        test_step: TBKeywordCall,
        keyword_path: str,
    ):
        resource_type, import_prefix = self._get_keyword_import(test_step, keyword_path)

        if resource_type not in self.used_imports:
            self.used_imports[resource_type] = {import_prefix}
        else:
            self.used_imports[resource_type].add(import_prefix)
        self.rf_keyword_call_information.append(
            RFKeywordCallInformation(
                name=test_step.spec.name,
                cbv_parameters=cbv_params,
                cbr_parameters=cbr_params,
                indent=indent,
                import_prefix=import_prefix,
                sequence_phase=test_step.spec.sequencePhase,
                is_atomic=True,
            )
        )

    def _get_keyword_import(self, test_step: TBKeywordCall, keyword_path: str) -> tuple[str, str]:
        for pattern in self.lib_pattern_list:
            match = pattern.search(keyword_path)
            if match:
                return LIBRARY_IMPORT_TYPE, get_matched_name(match)
        for pattern in self.res_pattern_list:
            match = pattern.search(keyword_path)
            if match:
                return RESOURCE_IMPORT_TYPE, keyword_path
        splitted_keyword_path = keyword_path.split(".")
        minimum_length_subdivision_path_length = 2
        if (
            len(splitted_keyword_path) >= minimum_length_subdivision_path_length
            and splitted_keyword_path[0] in self.config.library_root
        ):
            return LIBRARY_IMPORT_TYPE, splitted_keyword_path[1]
        if (
            len(splitted_keyword_path) >= minimum_length_subdivision_path_length
            and splitted_keyword_path[0] in self.config.resource_root
        ):
            return RESOURCE_IMPORT_TYPE, splitted_keyword_path[1]
        return UNKNOWN_IMPORT_TYPE, keyword_path

    def _append_compound_ia(
        self,
        cbr_params: dict[str, str],
        cbv_params: dict[str, str],
        indent: int,
        test_step: TBKeywordCall,
    ):
        self.rf_keyword_call_information.append(
            RFKeywordCallInformation(
                test_step.spec.name,
                cbv_parameters=cbv_params,
                cbr_parameters=cbr_params,
                indent=indent,
                sequence_phase=test_step.spec.sequencePhase,
                is_atomic=False,
            )
        )

    def _create_rf_keyword_calls(
        self, keyword_calls: list[RFKeywordCallInformation]
    ) -> list[list[Statement]]:
        keyword_lists: list[list[Statement]] = [[]]
        is_first_atomic = True
        # Compounds enclosing the current keyword call: their GROUP block or
        # COMMENT line, together with the call they were created from.
        open_compounds: list[tuple[Group | Comment, RFKeywordCallInformation]] = []
        for keyword_call in keyword_calls:
            if (
                not keyword_call.is_atomic
                and self.config.compound_keyword_logging == CompoundKeywordLogging.NONE
            ):
                continue
            while open_compounds and open_compounds[-1][1].indent >= keyword_call.indent:
                open_compounds.pop()
            if keyword_call.is_atomic:
                if (
                    self.is_splitting_ia(keyword_call, keyword_lists, len(keyword_lists) - 1)
                    and not is_first_atomic
                ):
                    new_phase = self._start_new_phase(keyword_lists[-1], open_compounds)
                    if keyword_lists[-1]:
                        keyword_lists.append(new_phase)
                    else:
                        keyword_lists[-1] = new_phase
                is_first_atomic = False
                node = self._create_rf_keyword(keyword_call)
            else:
                node = self._create_rf_compound_keyword(
                    keyword_call, self.config.compound_keyword_logging
                )
            self._innermost_container(keyword_lists[-1], open_compounds).append(node)
            if not keyword_call.is_atomic:
                open_compounds.append((node, keyword_call))
        return keyword_lists

    @staticmethod
    def _innermost_container(
        phase: list[Statement],
        open_compounds: list[tuple[Group | Comment, RFKeywordCallInformation]],
    ) -> list:
        """The body a new keyword call goes into: the innermost open GROUP, else the phase."""
        for node, _ in reversed(open_compounds):
            if Group and isinstance(node, Group):
                return node.body
        return phase

    def _start_new_phase(
        self,
        old_phase: list[Statement],
        open_compounds: list[tuple[Group | Comment, RFKeywordCallInformation]],
    ) -> list[Statement]:
        """Starts the phase a splitting keyword opens and carries the open compounds over.

        The split belongs right before the splitting keyword, so the compounds
        enclosing it continue in the new phase: one without content in the old
        phase moves there, one with content stays closed in the old phase and is
        reopened under the same name. 'open_compounds' is updated to the nodes
        of the new phase.
        """
        moved: set[int] = set()
        for index in reversed(range(len(open_compounds))):
            node = open_compounds[index][0]
            is_group = bool(Group) and isinstance(node, Group)
            # A GROUP sits in the body of the enclosing GROUP; COMMENT lines are flat.
            parent = open_compounds[index - 1][0].body if is_group and index else old_phase
            if (is_group and node.body) or not parent or parent[-1] is not node:
                break
            parent.pop()
            moved.add(id(node))

        new_phase: list[Statement] = []
        container: list = new_phase
        for index, (old_node, keyword_call) in enumerate(open_compounds):
            node = (
                old_node
                if id(old_node) in moved
                else self._create_rf_compound_keyword(
                    keyword_call, self.config.compound_keyword_logging
                )
            )
            open_compounds[index] = (node, keyword_call)
            container.append(node)
            if Group and isinstance(node, Group):
                container = node.body
        return new_phase

    def is_splitting_ia(self, keyword_call, keyword_lists, tc_index):
        return (
            re.search(
                self.config.testCaseSplitPathRegEx,
                f"{keyword_call.import_prefix}.{keyword_call.name}",
            )
            and keyword_lists[tc_index]
            and self.config.testCaseSplitPathRegEx
        )

    def _create_rf_setup_call(self, setup_keyword: RFKeywordCallInformation) -> Setup:
        cbr_parameters = self._create_cbr_parameters(setup_keyword)
        if cbr_parameters:
            logger.error("Variable assignment is not possible in [Setup].")
        import_prefix = self._get_keyword_import_prefix(setup_keyword)
        keyword_indent = self._get_keyword_indent(setup_keyword)
        cbv_parameters = self._create_cbv_parameters(setup_keyword)
        return Setup.from_params(
            name=f"{import_prefix}{setup_keyword.name}",
            args=tuple(cbv_parameters),
            indent=keyword_indent,
        )

    def _create_rf_teardown_call(
        self,
        teardown_keyword: RFKeywordCallInformation,
    ) -> Teardown:
        cbr_parameters = self._create_cbr_parameters(teardown_keyword)
        if cbr_parameters:
            logger.error("Variable assignment is not possible in [Teardown].")
        import_prefix = self._get_keyword_import_prefix(teardown_keyword)
        keyword_indent = self._get_keyword_indent(teardown_keyword)
        cbv_parameters = self._create_cbv_parameters(teardown_keyword)
        return Teardown.from_params(
            name=f"{import_prefix}{teardown_keyword.name}",
            args=tuple(cbv_parameters),
            indent=keyword_indent,
        )

    def _create_rf_keyword_from_keyword_list(
        self, keyword_name: str, keywords: list[RFKeywordCallInformation]
    ):
        keyword_calls_lists = self._create_rf_keyword_calls(keywords)
        keyword = Keyword(header=TestCaseName.from_params(keyword_name))
        keyword.body.extend(keyword_calls_lists[0])
        keyword.body.extend(LINE_SEPARATOR)
        return keyword

    def _create_rf_setup(self, setup_keywords: list[RFKeywordCallInformation]) -> Setup | None:
        rf_setup = None
        if len(setup_keywords) == 1:
            rf_setup = self._create_rf_setup_call(setup_keywords[0])
        elif len(setup_keywords) > 1:
            self.setup_keyword = self._create_rf_keyword_from_keyword_list(
                f"Setup-{self.uid}", setup_keywords
            )
            rf_setup = Setup.from_params(name=self.setup_keyword.name)
        return rf_setup

    def _get_teardown_params(self, keyword_calls: list[RFKeywordCallInformation]):
        if len(keyword_calls) == 1:
            keyword = keyword_calls[0]
            return {
                "name": f"{self._get_keyword_import_prefix(keyword)}{keyword.name}",
                "args": tuple(self._create_cbv_parameters(keyword)),
                "indent": self._get_keyword_indent(keyword),
            }
        return {"name": f"Teardown-{self.uid}"}

    def _create_rf_teardown(self, teardown_keywords: list[RFKeywordCall]) -> Setup | None:
        rf_teardown = None
        if len(teardown_keywords) == 1:
            rf_teardown = self._create_rf_teardown_call(teardown_keywords[0])
        elif len(teardown_keywords) > 1:
            self.teardown_keyword = self._create_rf_keyword_from_keyword_list(
                f"Teardown-{self.uid}", teardown_keywords
            )
            rf_teardown = Teardown.from_params(name=self.teardown_keyword.name)
        return rf_teardown

    def to_robot_ast_test_cases(
        self,
    ) -> list[
        TestCase
    ]:  # TODO: Separate testcase splitting from this method --> new method: to_robot_ast_test_case
        setup_keywords = list(
            filter(
                lambda keyword: keyword.sequence_phase == SequencePhase.Setup,
                self.rf_keyword_call_information,
            )
        )
        rf_setup = self._create_rf_setup(setup_keywords)
        test_step_keywords = list(
            filter(
                lambda keyword: keyword.sequence_phase == SequencePhase.TestStep,
                self.rf_keyword_call_information,
            )
        )
        rf_keyword_call_lists = self._create_rf_keyword_calls(test_step_keywords)
        teardown_keywords = list(
            filter(
                lambda keyword: keyword.sequence_phase == SequencePhase.Teardown,
                self.rf_keyword_call_information,
            )
        )
        rf_teardown = self._create_rf_teardown(teardown_keywords)
        rf_test_cases: list[TestCase] = []
        multiple_tests = len(rf_keyword_call_lists) > 1
        for index, rf_keywords in enumerate(rf_keyword_call_lists):
            phase_pattern = self.config.phase_pattern
            tc_name = (
                phase_pattern.format(
                    testcase=self.uid,
                    index=index + 1,
                    length=len(rf_keyword_call_lists),
                )
                if multiple_tests
                else self.uid
            )
            # suffix = f' : Phase {index + 1}/{len(rf_keyword_lists)}' if multiple_tests else ''
            # tc_name = f"{self.uid}{suffix}"  # TODO later UID or Comments
            rf_test_case = TestCase(header=TestCaseName.from_params(tc_name))
            if self.rf_tags:
                rf_test_case.body.append(RFTags.from_params(self.rf_tags))
            if index == 0 and rf_setup:
                rf_test_case.body.append(rf_setup)
            rf_test_case.body.extend(rf_keywords)
            if index == len(rf_keyword_call_lists) - 1 and rf_teardown:
                rf_test_case.body.append(rf_teardown)
            if index != len(rf_keyword_call_lists) - 1:
                rf_test_case.body.extend(LINE_SEPARATOR)
            rf_test_cases.append(rf_test_case)
        return rf_test_cases

    @staticmethod
    def _create_cbv_parameters(keyword: RFKeywordCallInformation) -> list[str]:
        parameters = []
        previous_arg_forces_named = False
        for name, value in keyword.cbv_parameters.items():
            if not value or value == "undef.":
                previous_arg_forces_named = True
                continue
            if re.match(r"^\*\* ?", name):
                escaped_value = RfTestCase.escape_argument_value(value, False, False)
                parameters.append(escaped_value)
            elif re.match(r"^\* ?", name):
                escaped_value = RfTestCase.escape_argument_value(value, False)
                parameters.append(escaped_value)
                previous_arg_forces_named = True
            elif re.search(r"(^-\ ?|=$)", name) or previous_arg_forces_named:
                escaped_value = RfTestCase.escape_argument_value(value, equal_sign_escaping=False)
                pure_name = re.sub(r"(^-\ ?|=$)", "", name)
                parameters.append(f"{pure_name}={escaped_value}")
                previous_arg_forces_named = True
            elif value.find("=") != -1 and value[: value.find("=")] in keyword.cbv_parameters:
                escaped_value = RfTestCase.escape_argument_value(value)
                parameters.append(escaped_value)
            else:
                escaped_value = RfTestCase.escape_argument_value(value, True, False)
                parameters.append(escaped_value)
        return parameters

    @staticmethod
    def escape_argument_value(value: str, space_escaping=True, equal_sign_escaping=True) -> str:
        if space_escaping:
            value = re.sub(r"^(?= )|(?<= )$|(?<= )(?= )", r"\\", value)
        if equal_sign_escaping:
            value = re.sub(r"(?<!\\)=", r"\=", value)
        return re.sub(r"^#", r"\#", value)

    @staticmethod
    def _create_cbr_parameters(
        keyword: RFKeywordCallInformation,
    ) -> list[str]:
        cbr_parameters = list(
            filter(lambda parameter: parameter != "", keyword.cbr_parameters.values())
        )
        for index, parameter in enumerate(cbr_parameters):
            if not parameter:
                logger.warning(
                    f"Keyword '{keyword.name}' has an undefined call-by-reference parameter value."
                )
                continue
            if not parameter.startswith("${"):
                cbr_parameters[index] = f"${{{parameter}}}"
        return cbr_parameters

    def _get_keyword_import_prefix(self, keyword: RFKeywordCallInformation) -> str:
        if not self.config.fully_qualified or not keyword.import_prefix:
            return ""
        for resource_pattern in self.res_pattern_list:
            resource_name_match = resource_pattern.search(keyword.import_prefix)
            if resource_name_match:
                return (
                    self.config.fully_qualified or False
                ) * f"{get_matched_name(resource_name_match)}."
        return f"{keyword.import_prefix}."

    def _get_keyword_indent(self, keyword: RFKeywordCallInformation) -> str:
        return (
            SEPARATOR * keyword.indent
            if self.config.compound_keyword_logging
            in [CompoundKeywordLogging.GROUP, CompoundKeywordLogging.COMMENT]
            else SEPARATOR
        )

    def _create_rf_keyword(self, keyword: RFKeywordCallInformation) -> RFKeywordCall:
        import_prefix = self._get_keyword_import_prefix(keyword)
        keyword_indent = self._get_keyword_indent(keyword)
        cbv_parameters = self._create_cbv_parameters(keyword)
        cbr_parameters = self._create_cbr_parameters(keyword)
        return RFKeywordCall.from_params(
            assign=tuple(cbr_parameters),
            name=f"{import_prefix}{keyword.name}",
            args=tuple(cbv_parameters),
            indent=keyword_indent,
        )

    def _create_rf_compound_keyword(
        self,
        keyword: RFKeywordCallInformation,
        compound_keyword_type=CompoundKeywordLogging.COMMENT,
    ) -> Comment | Group:
        keyword_indent = " " * (keyword.indent * 4)
        if Group and compound_keyword_type == CompoundKeywordLogging.GROUP:
            return Group(
                GroupHeader.from_params(
                    escape_consecutive_spaces(keyword.name), indent=keyword_indent
                ),
                end=End.from_params(keyword_indent),
            )

        return Comment.from_params(
            comment=self._generate_compound_keyword_comment(keyword),
            indent=keyword_indent,
        )  # TODO  prio later key=value als named erlauben config?

    @staticmethod
    def _generate_compound_keyword_comment(
        keyword: RFKeywordCallInformation,
    ) -> str:
        cbr_params = SEPARATOR.join(
            [
                f"{param_name}={param_value}"
                for param_name, param_value in keyword.cbr_parameters.items()
            ]
        )
        cbv_params = SEPARATOR.join(
            [
                f"{param_name}={param_value}"
                for param_name, param_value in keyword.cbv_parameters.items()
            ]
        )
        cmd = []
        if cbr_params:
            cmd.append(cbr_params)
        cmd.append(keyword.name)
        if cbv_params:
            cmd.append(cbv_params)
        return f"# {SEPARATOR.join(cmd)}"

    def _get_params_by_use_type(
        self, test_step: TBKeywordCall, *param_use_types: ParameterEvaluationType
    ) -> dict[str, str]:
        return {
            parameter.name: parameter_value(
                parameter, test_step, self.steps_by_id, self.config.attachments_variable
            )
            for parameter in test_step.spec.callParameters
            if parameter.evaluationType in param_use_types
        }


def parameter_value(
    parameter: ParameterSummary,
    test_step: TBKeywordCall,
    steps_by_id: dict[str, TBKeywordCall],
    attachments_variable: str = "ITB_ATTACHMENTS_DIR",
) -> str:
    """The value a call parameter contributes to the generated keyword call.

    An attachment becomes a path below the attachments variable, or - with an
    empty variable name - a path relative to the report's attachments directory.
    """
    if not parameter.value:
        return ""
    if parameter.valueType != RepresentativeType.Attachment:
        return parameter.value
    data_type = attachment_data_type(parameter, test_step, steps_by_id)
    if data_type is None:
        logger.warning(
            f"Attachment '{parameter.value}' of parameter '{parameter.name}' in "
            f"'{test_step.spec.name}' has no data type, so its location in the report is "
            "unknown. The file name is used as is."
        )
        return parameter.value
    parts = [REPRESENTATIVES_DIR, f"DT-{data_type.key}", parameter.value]
    if attachments_variable:
        parts.insert(0, f"${{{attachments_variable}}}")
    return "/".join(parts)


def attachments_variable_section(
    config: Configuration, suite_directory: PurePath, uses_variable: bool
) -> VariableSection | None:
    """The '*** Variables ***' section pointing a suite to the exported attachments.

    Only for a suite that refers to the variable ('uses_variable'), and only when
    attachments are exported ('attachments-directory') and addressed through a
    variable ('attachments-variable'). A '--variable' on the Robot command line
    still wins over this default.
    """
    if not uses_variable:
        return None
    export = attachments_export(config)
    if export is None or not config.attachments_variable:
        return None
    section = VariableSection(header=SectionHeader.from_params(Token.VARIABLE_HEADER))
    section.body.append(
        Variable.from_params(
            f"${{{config.attachments_variable}}}", variable_value(export, suite_directory)
        )
    )
    section.body.extend(SECTION_SEPARATOR)
    return section


def attachment_data_type(
    parameter: ParameterSummary, test_step: TBKeywordCall, steps_by_id: dict[str, TBKeywordCall]
) -> DataTypeSummary | None:
    """The data type that owns an attachment representative.

    Inside a compound keyword the value is passed down through parameter aliases:
    'parameterValue.key' names the parameter of the calling keyword the value came
    from. Only the outermost parameter carries the data type, so follow the chain up.
    """
    while parameter.dataType is None:
        if parameter.parameterValue is None or test_step.parentID is None:
            return None
        parent_step = steps_by_id.get(test_step.parentID)
        if parent_step is None:
            return None
        parent_parameter = next(
            (
                candidate
                for candidate in parent_step.spec.callParameters
                if candidate.key == parameter.parameterValue.key
            ),
            None,
        )
        if parent_parameter is None:
            return None
        parameter, test_step = parent_parameter, parent_step
    return parameter.dataType


def create_test_suites(
    test_case_set_catalog: dict[str, TestCaseSet],
    path_resolver: PathResolver,
    config: Configuration,
) -> dict[str, File]:
    if not Group:
        if config.compound_keyword_logging == CompoundKeywordLogging.GROUP:
            logger.warning(
                f"You're using Robot Framework {get_full_version()} "
                "which does not support 'Robot Framework Groups'. "
                "Compound keywords are logged as 'COMMENT'. To hide this warning, "
                "set '--compound-keyword-logging' to 'COMMENT' or 'NONE'."
            )
        else:
            logger.debug(
                f"You're using Robot Framework {get_full_version()} "
                "which does not support 'Robot Framework Groups'. Consider updating to "
                "newer Robot Framework version to get enhanced logging for compound keywords."
            )
    tcs_paths = path_resolver.tcs_paths
    test_suites = {}
    for uid, test_case_set in test_case_set_catalog.items():
        test_suites[uid] = RobotSuiteFileBuilder(
            test_case_set, tcs_paths[uid], config
        ).create_test_suite_file()
    tt_paths = path_resolver.tt_paths
    for uid, test_theme in path_resolver.tt_catalog.items():
        test_suites[uid] = RobotInitFileBuilder(
            test_theme, tt_paths[uid], config
        ).create_init_file()
    return test_suites


class RobotInitFileBuilder:
    def __init__(
        self,
        test_theme: TestThemeNode,
        tt_path: PurePath,
        config: Configuration,
    ) -> None:
        self.test_theme = test_theme
        self.tt_path = PurePath(tt_path)
        self.config = config

    def create_init_file(self) -> File:
        sections = [self._create_setting_section()]
        return File(sections, source=str(self.tt_path / "__init__"))

    def _create_setting_section(self) -> SettingSection:
        setting_section = SettingSection(header=SectionHeader.from_params(Token.SETTING_HEADER))
        setting_section_meta_data = self._get_setting_section_metadata()
        setting_section.body.extend(
            [
                create_meta_data(metadata_name, metadata_value)
                for metadata_name, metadata_value in setting_section_meta_data.items()
            ]
        )
        return setting_section

    def _get_setting_section_metadata(self) -> dict[str, str]:
        meta_data = {
            "UniqueID": self.test_theme.base.uniqueID,
            "Numbering": self.test_theme.base.numbering,
        }
        if self.test_theme.spec:
            meta_data["Specification Status"] = self.test_theme.spec.status.value
        return meta_data


def create_meta_data(name, value):
    tokens = [
        Token(Metadata, "Metadata", 1),
        Token(SEPARATOR, "    ", 2),
        Token("NAME", name, 3),
        Token(SEPARATOR, "    ", 4),
        Token("ARGUMENT", value, 5),
        Token("EOL", "\n", 6),
    ]
    return Metadata(tokens)


class RobotSuiteFileBuilder:
    def __init__(
        self, test_case_set: TestCaseSet, tcs_path: PurePath, config: Configuration
    ) -> None:
        self.test_case_set = test_case_set
        self.tcs_path = tcs_path
        self.config = config
        self._rf_test_cases: list[RfTestCase] = [
            RfTestCase(test_case_details=test_case, config=config)
            for test_case in self.test_case_set.test_cases.values()
        ]
        self.setup_keywords: list[Keyword] = []
        self.teardown_keywords: list[Keyword] = []

    def create_test_suite_file(self) -> File:
        sections = [self._create_setting_section()]
        variable_section = attachments_variable_section(
            self.config,
            self.tcs_path.parent,
            any(test_case.uses_attachments_variable for test_case in self._rf_test_cases),
        )
        if variable_section:
            sections.append(variable_section)
        sections.append(self._create_test_case_section())
        keyword_section = self._create_keywords_section()
        if keyword_section:
            sections[-1].body.extend(SECTION_SEPARATOR)
            sections.append(keyword_section)
        return File(sections, source=str(self.tcs_path))

    def _create_test_case_section(self) -> TestCaseSection:
        test_case_section = TestCaseSection(header=SectionHeader.from_params(Token.TESTCASE_HEADER))
        robot_ast_test_cases = []
        for index, test_case in enumerate(self._rf_test_cases):
            logger.debug(f"Processing test case: {test_case.uid}")
            robot_ast_test_cases.extend(test_case.to_robot_ast_test_cases())
            if index != len(self._rf_test_cases) - 1:
                robot_ast_test_cases[-1].body.extend(LINE_SEPARATOR)
            if test_case.setup_keyword:
                self.setup_keywords.append(test_case.setup_keyword)
            if test_case.teardown_keyword:
                self.teardown_keywords.append(test_case.teardown_keyword)
        test_case_section.body.extend(robot_ast_test_cases)
        return test_case_section

    def _create_keywords_section(self) -> KeywordSection | None:
        if not self.setup_keywords and not self.teardown_keywords:
            return None
        keywords_section = KeywordSection(header=SectionHeader.from_params(Token.KEYWORD_HEADER))
        keywords_section.body.extend(self.setup_keywords)
        keywords_section.body.extend(self.teardown_keywords)
        return keywords_section

    def _get_used_subdivisions(self) -> dict[str, set[str]]:
        import_dict: dict[str, set[str]] = {}
        for test_case in self._rf_test_cases:
            for root, import_names in test_case.used_imports.items():
                if root not in import_dict:
                    import_dict[root] = import_names
                else:
                    import_dict[root].update(import_names)
        return import_dict

    def _create_rf_variable_imports(self) -> list[VariablesImport]:
        return [
            VariablesImport.from_params(name=variable_file)
            for variable_file in self.config.forced_import.variables
        ]

    def _create_rf_resource_imports(self, import_dict: dict[str, set[str]]) -> list[ResourceImport]:
        resources = {
            str(resource)
            for resource_root, resources in import_dict.items()
            for resource in resources
            if not self._is_library(resource_root) and self._is_resource(resource_root)
        }
        resources.update(self.config.forced_import.resources)
        resource_paths = {
            self._create_resource_path(resource) for resource in sorted(resources)
        }  # TODO Fix Paths to correct models
        return [ResourceImport.from_params(res) for res in sorted(resource_paths)]

    def _get_resource_name(self, resource: str) -> str | None:
        resource_path_part = resource.rsplit(".", maxsplit=1)[-1]
        for resource_regex in self.config.resource_regex:
            resource_name_match = re.search(resource_regex, resource_path_part, flags=re.IGNORECASE)
            if resource_name_match:
                return get_matched_name(resource_name_match)
        if resource_path_part:
            return resource_path_part.strip()
        return None

    def _get_resource_directory_path_index(self, resource: str) -> int | None:
        splitted_keyword_path = resource.split(".")
        for index, part in enumerate(splitted_keyword_path):
            # search, not match: the pattern may hit anywhere in the segment, so
            # a plain marker like '\[Robot-Resources\]' works without a '.*'
            # prefix - consistent with how library-regex/resource-regex behave.
            resource_directory_match = re.search(
                self.config.resource_directory_regex, part, flags=re.IGNORECASE
            )
            if resource_directory_match:
                return index
        return None

    def _get_resource_path_index(self, resource: str) -> int | None:
        return len(resource.split(".")) - 1 if resource else None

    def _create_resource_path(self, resource: str) -> str:
        splitted_keyword_path = resource.split(".")
        resource_dir_index = self._get_resource_directory_path_index(resource)
        resource_name = self._get_resource_name(resource)
        resource_name_index = self._get_resource_path_index(resource)
        cropped_keyword_path = []
        if resource_dir_index is None:
            resource_path = Path(
                self.config.resource_directory,
                f"{resource_name}.resource",
            ).as_posix()
        else:
            cropped_keyword_path.extend(
                splitted_keyword_path[resource_dir_index + 1 : resource_name_index]
            )
            resource_path = Path(
                self.config.resource_directory,
                *cropped_keyword_path,
                f"{resource_name}.resource",
            ).as_posix()
        resource_path = self.config.subdivisionsMapping.resources.get(resource_name, resource_path)
        resource_path = re.sub(
            r"^{resourceDirectory}", self.config.resource_directory, resource_path
        )
        root_path = Path(os.curdir).absolute()
        return re.sub(
            RELATIVE_RESOURCE_INDICATOR,
            str(root_path).replace("\\", "/"),
            resource_path,
        )

    def _replace_relative_resource_indicator(self, path: Path | str) -> str:
        root_path = Path(os.curdir).absolute()
        return re.sub(
            RELATIVE_RESOURCE_INDICATOR,
            str(root_path).replace("\\", ROBOT_PATH_SEPARATOR),
            str(path),
            flags=re.IGNORECASE,
        ).replace("\\", ROBOT_PATH_SEPARATOR)

    def _get_relative_resource_directory(self) -> str:
        root_path = Path(os.curdir).absolute()
        return re.sub(
            RELATIVE_RESOURCE_INDICATOR,
            str(root_path).replace("\\", ROBOT_PATH_SEPARATOR),
            self.config.resource_directory,
            flags=re.IGNORECASE,
        ).replace("\\", ROBOT_PATH_SEPARATOR)

    @staticmethod
    def _is_library(root_subdivision: str) -> bool:
        return root_subdivision == LIBRARY_IMPORT_TYPE

    @staticmethod
    def _is_resource(root_subdivision: str) -> bool:
        return root_subdivision == RESOURCE_IMPORT_TYPE

    def _create_rf_library_imports(self, import_dict: dict[str, set[str]]) -> list[LibraryImport]:
        libraries = {
            str(library)
            for library_root, libraries in import_dict.items()
            for library in libraries
            if self._is_library(library_root)
        }
        libraries.update(self.config.forced_import.libraries)
        lib_imports = {
            self.config.subdivisionsMapping.libraries.get(library, library) for library in libraries
        }
        return [LibraryImport.from_params(lib) for lib in sorted(lib_imports)]

    def _create_rf_test_tags(self) -> TestTags | None:
        tb_keyword_names = [tag.name for tag in self.test_case_set.details.spec.tags]
        udfs = [
            robot_tag_from_udf(udf)
            for udf in self.test_case_set.details.spec.udfs
            if robot_tag_from_udf(udf)
        ]
        test_tags = tb_keyword_names + udfs
        if test_tags:
            return TestTags.from_params(test_tags)
        return None

    def _create_rf_unknown_imports(self, import_dict: dict[str, set[str]]) -> list[Comment]:
        unknown_imports = {
            str(unknown_import)
            for root_subdivision, unknown_imports in import_dict.items()
            for unknown_import in unknown_imports
            if not self._is_library(root_subdivision) and not self._is_resource(root_subdivision)
        }
        if unknown_imports:
            logger.warning(
                f"{self.test_case_set.details.uniqueID} has unknown imports. "
                "TestBench subdivisions that correspond to libraries or resources "
                "must be mapped via one of the following options: 'library-regex', "
                "'resource-regex', 'library-root', 'resource-root'. "
                "The following subdivisions could not be identified "
                f"as library or resource: {sorted(unknown_imports)}."
            )
        return [
            Comment.from_params(comment=f"# UNKNOWN    {unknown}", indent="")
            for unknown in sorted(unknown_imports)
        ]

    def _create_setting_section(self) -> SettingSection:
        subdivisions = self._get_used_subdivisions()
        setting_section = SettingSection(header=SectionHeader.from_params(Token.SETTING_HEADER))
        setting_section.body.extend(self._create_rf_variable_imports())
        setting_section.body.extend(self._create_rf_library_imports(subdivisions))
        setting_section.body.extend(self._create_rf_resource_imports(subdivisions))
        setting_section.body.extend(self._create_rf_unknown_imports(subdivisions))
        setting_section_meta_data = self.test_case_set.metadata
        for metadata_name, metadata_value in self.config.metadata.items():
            if metadata_name in setting_section_meta_data:
                # UniqueID, Name and Numbering are written by the generator and
                # used by fetch-results to match the suite back to TestBench -
                # they must not be overridden by configured metadata.
                logger.warning(
                    f"Configured metadata '{metadata_name}' is ignored: the name is "
                    f"reserved for the generated suite metadata."
                )
                continue
            setting_section_meta_data[metadata_name] = interpolate_metadata_value(
                str(metadata_value), {"tcs": self.test_case_set.details}
            )
        setting_section.body.extend(
            [
                create_meta_data(metadata_name, metadata_value)
                for metadata_name, metadata_value in setting_section_meta_data.items()
            ]
        )
        setting_section.body.append(self._create_rf_test_tags())
        setting_section.body.extend(SECTION_SEPARATOR)
        return setting_section
