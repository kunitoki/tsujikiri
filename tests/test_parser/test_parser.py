"""Integration tests for parser.py — parse combined.hpp via libclang."""

from __future__ import annotations

import ctypes
import io
import subprocess as _subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import clang
from clang import cindex as ci
from clang.cindex import AccessSpecifier, CursorKind

from tsujikiri.configurations import SourceConfig
from tsujikiri.ir import IRClass, IRModule
from tsujikiri.tir import TIRModule, upgrade_module
from tsujikiri.parser import (
    parse_translation_unit,
    parse_translation_unit_ir,
    _bind_cursor_predicate,
    _canonicalize_operator,
    _collect_attr_blocks,
    _get_attributes,
    _get_default_value,
    _get_deprecation_message,
    _get_sdk_path,
    _is_inline_namespace,
    _is_scoped_enum,
    _param_types_from_fn_tokens,
    _parse_class,
    _parse_enum,
    _parse_parameters,
    _read_source_lines,
    _reset_caches,
    _source_file,
    _type_from_tokens,
    _SOURCE_CACHE,
)

HERE = Path(__file__).parent


class TestNamespaceAndTopLevel:
    def test_classes_found(self, parsed_module):
        names = {c.name for c in parsed_module.classes}
        assert "Shape" in names
        assert "Circle" in names
        assert "Calculator" in names

    def test_enum_found(self, parsed_module):
        names = {e.name for e in parsed_module.enums}
        assert "Color" in names

    def test_free_functions_found(self, parsed_module):
        names = {f.name for f in parsed_module.functions}
        assert "computeArea" in names

    def test_module_name(self, parsed_module):
        assert parsed_module.name == "combined"


class TestEnumParsing:
    def test_color_values(self, parsed_module):
        color = next(e for e in parsed_module.enums if e.name == "Color")
        value_names = {v.name for v in color.values}
        assert {"Red", "Green", "Blue"} == value_names

    def test_color_value_integers(self, parsed_module):
        color = next(e for e in parsed_module.enums if e.name == "Color")
        by_name = {v.name: v.value for v in color.values}
        assert by_name["Red"] == 0
        assert by_name["Green"] == 1
        assert by_name["Blue"] == 2

    def test_enum_qualified_name(self, parsed_module):
        color = next(e for e in parsed_module.enums if e.name == "Color")
        assert "mylib" in color.qualified_name


class TestShapeClass:
    def _shape(self, parsed_module):
        return next(c for c in parsed_module.classes if c.name == "Shape")

    def test_namespace(self, parsed_module):
        assert self._shape(parsed_module).namespace == "mylib"

    def test_qualified_name(self, parsed_module):
        assert "mylib" in self._shape(parsed_module).qualified_name

    def test_constructors(self, parsed_module):
        shape = self._shape(parsed_module)
        assert len(shape.constructors) >= 1

    def test_methods_present(self, parsed_module):
        shape = self._shape(parsed_module)
        method_names = {m.name for m in shape.methods}
        assert "area" in method_names
        assert "perimeter" in method_names
        assert "getName" in method_names
        assert "setName" in method_names

    def test_area_is_const(self, parsed_module):
        shape = self._shape(parsed_module)
        area = next(m for m in shape.methods if m.name == "area")
        assert area.is_const is True

    def test_area_is_virtual(self, parsed_module):
        shape = self._shape(parsed_module)
        area = next(m for m in shape.methods if m.name == "area")
        assert area.is_virtual is True

    def test_area_is_pure_virtual(self, parsed_module):
        shape = self._shape(parsed_module)
        area = next(m for m in shape.methods if m.name == "area")
        assert area.is_pure_virtual is True

    def test_area_is_noexcept(self, parsed_module):
        shape = self._shape(parsed_module)
        area = next(m for m in shape.methods if m.name == "area")
        assert area.is_noexcept is True

    def test_perimeter_not_noexcept(self, parsed_module):
        shape = self._shape(parsed_module)
        perimeter = next(m for m in shape.methods if m.name == "perimeter")
        assert perimeter.is_noexcept is False

    def test_class_is_abstract(self, parsed_module):
        shape = self._shape(parsed_module)
        assert shape.is_abstract is True

    def test_class_has_virtual_methods(self, parsed_module):
        shape = self._shape(parsed_module)
        assert shape.has_virtual_methods is True

    def test_default_ctor_noexcept(self, parsed_module):
        shape = self._shape(parsed_module)
        default_ctor = next(c for c in shape.constructors if not c.parameters)
        assert default_ctor.is_noexcept is True

    def test_explicit_ctor(self, parsed_module):
        shape = self._shape(parsed_module)
        name_ctor = next(c for c in shape.constructors if c.parameters)
        assert name_ctor.is_explicit is True

    def test_default_ctor_not_explicit(self, parsed_module):
        shape = self._shape(parsed_module)
        default_ctor = next(c for c in shape.constructors if not c.parameters)
        assert default_ctor.is_explicit is False

    def test_field_scale(self, parsed_module):
        shape = self._shape(parsed_module)
        field_names = {f.name for f in shape.fields}
        assert "scale_" in field_names

    def test_no_bases(self, parsed_module):
        shape = self._shape(parsed_module)
        assert shape.bases == []  # Shape has no base classes

    def test_getname_has_skip_attribute(self, parsed_module):
        shape = self._shape(parsed_module)
        getName = next(m for m in shape.methods if m.name == "getName")
        assert any("tsujikiri::skip" in a for a in getName.attributes)

    def test_setname_has_rename_attribute(self, parsed_module):
        shape = self._shape(parsed_module)
        setName = next(m for m in shape.methods if m.name == "setName")
        assert any("tsujikiri::rename" in a for a in setName.attributes)

    def test_getscale_has_custom_attribute(self, parsed_module):
        shape = self._shape(parsed_module)
        getScale = next(m for m in shape.methods if m.name == "getScale")
        assert any("mygame::no_export" in a for a in getScale.attributes)

    def test_area_has_no_attributes(self, parsed_module):
        shape = self._shape(parsed_module)
        area = next(m for m in shape.methods if m.name == "area")
        assert area.attributes == []


class TestCircleClass:
    def _circle(self, parsed_module):
        return next(c for c in parsed_module.classes if c.name == "Circle")

    def test_inherits_from_shape(self, parsed_module):
        circle = self._circle(parsed_module)
        assert any(b.qualified_name == "mylib::Shape" for b in circle.bases)

    def test_base_access_is_public(self, parsed_module):
        circle = self._circle(parsed_module)
        shape_base = next(b for b in circle.bases if b.qualified_name == "mylib::Shape")
        assert shape_base.access == "public"

    def test_overloaded_resize(self, parsed_module):
        circle = self._circle(parsed_module)
        resize_methods = [m for m in circle.methods if m.name == "resize"]
        assert len(resize_methods) == 2
        assert all(m.is_overload for m in resize_methods)

    def test_radius_field(self, parsed_module):
        circle = self._circle(parsed_module)
        field_names = {f.name for f in circle.fields}
        assert "radius_" in field_names

    def test_default_ctor_noexcept(self, parsed_module):
        circle = self._circle(parsed_module)
        default_ctor = next(c for c in circle.constructors if not c.parameters)
        assert default_ctor.is_noexcept is True

    def test_explicit_ctor(self, parsed_module):
        circle = self._circle(parsed_module)
        radius_ctor = next(c for c in circle.constructors if c.parameters)
        assert radius_ctor.is_explicit is True

    def test_area_noexcept(self, parsed_module):
        circle = self._circle(parsed_module)
        area = next(m for m in circle.methods if m.name == "area")
        assert area.is_noexcept is True

    def test_class_not_abstract(self, parsed_module):
        circle = self._circle(parsed_module)
        assert circle.is_abstract is False


class TestCalculatorClass:
    def _calc(self, parsed_module):
        return next(c for c in parsed_module.classes if c.name == "Calculator")

    def test_overloaded_add(self, parsed_module):
        calc = self._calc(parsed_module)
        add_methods = [m for m in calc.methods if m.name == "add"]
        assert len(add_methods) == 2
        assert all(m.is_overload for m in add_methods)

    def test_static_max(self, parsed_module):
        calc = self._calc(parsed_module)
        max_methods = [m for m in calc.methods if m.name == "max"]
        assert len(max_methods) == 2
        assert all(m.is_static for m in max_methods)
        assert all(m.is_overload for m in max_methods)

    def test_getValue_is_const(self, parsed_module):
        calc = self._calc(parsed_module)
        get_value = next(m for m in calc.methods if m.name == "getValue")
        assert get_value.is_const is True

    def test_field_value(self, parsed_module):
        calc = self._calc(parsed_module)
        assert any(f.name == "value_" for f in calc.fields)


class TestFreeFunctions:
    def test_computeArea_overloaded(self, parsed_module):
        fns = [f for f in parsed_module.functions if f.name == "computeArea"]
        assert len(fns) == 2
        assert all(f.is_overload for f in fns)

    def test_computeArea_return_type(self, parsed_module):
        fn = next(f for f in parsed_module.functions if f.name == "computeArea")
        assert "double" in fn.return_type

    def test_computeArea_single_param_is_noexcept(self, parsed_module):
        fns = [f for f in parsed_module.functions if f.name == "computeArea"]
        single = next(f for f in fns if len(f.parameters) == 1)
        assert single.is_noexcept is True

    def test_computeArea_two_params_not_noexcept(self, parsed_module):
        fns = [f for f in parsed_module.functions if f.name == "computeArea"]
        two_param = next(f for f in fns if len(f.parameters) == 2)
        assert two_param.is_noexcept is False


class TestNamespaceFiltering:
    def test_only_mylib_namespace(self, parsed_module):
        for cls in parsed_module.classes:
            assert cls.namespace == "mylib"

    def test_class_by_name_populated(self, parsed_module):
        assert "Shape" in parsed_module.class_by_name
        assert "Circle" in parsed_module.class_by_name


# ---------------------------------------------------------------------------
# Unit tests for private helpers
# ---------------------------------------------------------------------------


class TestSourceFileHelper:
    def test_returns_none_when_no_file(self):
        cursor = MagicMock()
        cursor.location.file = None
        assert _source_file(cursor) is None


class TestParseTranslationUnitErrors:
    def test_raises_file_not_found(self):
        src = SourceConfig(path="/definitely/does/not/exist.hpp")
        with pytest.raises(FileNotFoundError, match="Source file not found"):
            parse_translation_unit(src, [], "test")

    def test_verbose_mode_prints_to_stderr(self, tmp_path: Path) -> None:
        """verbose=True exercises the two diagnostic print branches (722, 796-797)."""
        hpp = tmp_path / "verbose.hpp"
        hpp.write_text("namespace ns { int foo(); }\n", encoding="utf-8")
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17"])
        buf = io.StringIO()
        with patch("tsujikiri.parser.sys.stderr", buf):
            module = parse_translation_unit(src, ["ns"], "verbose_test", verbose=True)
        output = buf.getvalue()
        assert "args=" in output
        assert "IR built" in output
        assert module is not None


# ---------------------------------------------------------------------------
# Nested classes and enums (nested_types.hpp)
# ---------------------------------------------------------------------------


class TestNestedTypes:
    def test_container_class_found(self, nested_parsed_module):
        names = {c.name for c in nested_parsed_module.classes}
        assert "Container" in names

    def test_nested_enum_parsed(self, nested_parsed_module):
        container = next(c for c in nested_parsed_module.classes if c.name == "Container")
        enum_names = {e.name for e in container.enums}
        assert "Status" in enum_names

    def test_nested_enum_values(self, nested_parsed_module):
        container = next(c for c in nested_parsed_module.classes if c.name == "Container")
        status = next(e for e in container.enums if e.name == "Status")
        value_names = {v.name for v in status.values}
        assert "Active" in value_names
        assert "Inactive" in value_names

    def test_inner_class_parsed(self, nested_parsed_module):
        container = next(c for c in nested_parsed_module.classes if c.name == "Container")
        inner_names = {c.name for c in container.inner_classes}
        assert "Item" in inner_names

    def test_inner_class_qualified_name(self, nested_parsed_module):
        container = next(c for c in nested_parsed_module.classes if c.name == "Container")
        item = next(c for c in container.inner_classes if c.name == "Item")
        assert "Container" in item.qualified_name
        assert "Item" in item.qualified_name

    def test_toplevel_non_namespace_triggers_continue(self, nested_parsed_module):
        # nested_types.hpp has a top-level typedef; parser skips it (continue)
        # If parsing succeeded, the continue branch was exercised
        assert nested_parsed_module.name == "nested"


# ---------------------------------------------------------------------------
# Unit tests for attribute-extraction helpers
# ---------------------------------------------------------------------------


class TestCollectAttrBlocks:
    def test_empty_string(self):
        assert _collect_attr_blocks("") == []

    def test_no_attribute_syntax(self):
        assert _collect_attr_blocks("void method();") == []

    def test_single_attribute(self):
        assert _collect_attr_blocks("[[tsujikiri::skip]]") == ["tsujikiri::skip"]

    def test_attribute_with_arg(self):
        result = _collect_attr_blocks('[[tsujikiri::rename("foo")]]')
        assert result == ['tsujikiri::rename("foo")']

    def test_two_attrs_in_one_block(self):
        result = _collect_attr_blocks("[[ns::a, ns::b]]")
        assert result == ["ns::a", "ns::b"]

    def test_attribute_in_trailing_text(self):
        result = _collect_attr_blocks(" [[myns::tag]];")
        assert "myns::tag" in result

    def test_empty_part_from_trailing_comma_ignored(self):
        """``[[ns::a, ]]`` splits into 'ns::a' and '' — the empty part must be skipped."""
        result = _collect_attr_blocks("[[ns::a, ]]")
        assert result == ["ns::a"]

    def test_clang_annotate_parts_are_dropped(self):
        """``clang::annotate(...)`` is reported by libclang, not by the text scan."""
        result = _collect_attr_blocks('[[clang::annotate("tsujikiri::skip")]]')
        assert result == []

    def test_clang_annotate_dropped_among_other_attrs(self):
        """A namespace attribute in the same block survives, annotate does not."""
        result = _collect_attr_blocks('[[tsujikiri::skip, clang::annotate("keep")]]')
        assert result == ["tsujikiri::skip"]

    def test_commas_inside_arguments_do_not_split(self):
        result = _collect_attr_blocks('[[tsujikiri::rename_argument("r", "radius"), tsujikiri::skip]]')
        assert result == ['tsujikiri::rename_argument("r", "radius")', "tsujikiri::skip"]

    def test_commas_inside_string_literals_do_not_split(self):
        result = _collect_attr_blocks("""[[tsujikiri::param("x", "a, b (c"), ns::t('a,b')]]""")
        assert result == ['tsujikiri::param("x", "a, b (c")', "ns::t('a,b')"]

    def test_escaped_quote_inside_string(self):
        result = _collect_attr_blocks(r'[[tsujikiri::doc("say \"hi, there\"")]]')
        assert result == [r'tsujikiri::doc("say \"hi, there\"")']

    def test_nested_parentheses(self):
        result = _collect_attr_blocks("[[ns::f(g(a, b), c), ns::h]]")
        assert result == ["ns::f(g(a, b), c)", "ns::h"]

    def test_similar_but_unrelated_name_is_kept(self):
        """Only the exact ``clang::annotate`` prefix is dropped, not lookalikes."""
        result = _collect_attr_blocks("[[clang::annotated]]")
        assert result == ["clang::annotated"]


class TestReadSourceLines:
    def test_oserror_returns_empty(self):
        fake = "/no/such/file_unique_test_path_xyzzy.hpp"
        _SOURCE_CACHE.pop(fake, None)
        with patch("builtins.open", side_effect=OSError("no file")):
            result = _read_source_lines(fake)
        assert result == []

    def test_caches_result(self, tmp_path):
        f = tmp_path / "cached.hpp"
        f.write_text("int x;\n")
        path = str(f)
        _SOURCE_CACHE.pop(path, None)
        first = _read_source_lines(path)
        second = _read_source_lines(path)
        assert first is second  # same list object from cache


class TestGetAttributesHelpers:
    def test_no_file_returns_empty(self):
        cursor = MagicMock()
        cursor.location.file = None
        assert _get_attributes(cursor) == []

    def test_empty_file_returns_empty(self, tmp_path):
        f = tmp_path / "empty.hpp"
        f.write_text("")
        _SOURCE_CACHE.pop(str(f), None)
        cursor = MagicMock()
        cursor.location.file.name = str(f)
        cursor.extent.start.line = 1
        cursor.extent.start.column = 1
        cursor.extent.end.line = 1
        cursor.extent.end.column = 1
        assert _get_attributes(cursor) == []

    @staticmethod
    def _cursor_at(path: Path, line: int, column: int, end_column: int) -> MagicMock:
        _SOURCE_CACHE.pop(str(path), None)
        cursor = MagicMock()
        cursor.location.file.name = str(path)
        cursor.extent.start.line = line
        cursor.extent.start.column = column
        cursor.extent.end.line = line
        cursor.extent.end.column = end_column
        cursor.get_children.return_value = []
        return cursor

    def test_extent_including_same_line_leading_attribute(self, tmp_path: Path) -> None:
        """clang 21+: the extent of ``[[a]] void f();`` starts at ``[[``; only leading blocks are taken."""
        f = tmp_path / "same_line.hpp"
        f.write_text('    [[tsujikiri::rename_argument("q", "quality")]] [[ns::b]] void f(int q);\n')
        cursor = self._cursor_at(f, 1, 5, len(f.read_text()))
        assert _get_attributes(cursor) == ['tsujikiri::rename_argument("q", "quality")', "ns::b"]

    def test_terminated_line_without_leading_attribute(self, tmp_path: Path) -> None:
        f = tmp_path / "not_leading.hpp"
        f.write_text("int g(); [[ns::a]] void f();\n")
        cursor = self._cursor_at(f, 1, 1, len(f.read_text()))
        assert _get_attributes(cursor) == []

    def test_constructor_attributes_from_source(self, tmp_path: Path) -> None:
        f = tmp_path / "ctor_attrs.hpp"
        f.write_text(
            "namespace ar {\n"
            "class Circle {\n"
            "public:\n"
            '    [[tsujikiri::rename_argument("r_", "radius"), tsujikiri::returns("A circle, centred.")]]\n'
            "    Circle(double r_);\n"
            '    [[tsujikiri::param("s", "Scale, in units.")]] Circle(float s);\n'
            "};\n"
            "}\n"
        )
        _SOURCE_CACHE.pop(str(f), None)
        module = parse_translation_unit(SourceConfig(path=str(f), parse_args=["-std=c++17"]), ["ar"], "ar")
        ctors = module.classes[0].constructors
        assert ctors[0].attributes == [
            'tsujikiri::rename_argument("r_", "radius")',
            'tsujikiri::returns("A circle, centred.")',
        ]
        assert ctors[1].attributes == ['tsujikiri::param("s", "Scale, in units.")']

    def test_previous_line_attribute(self, parsed_module):
        # combined.hpp has [[mygame::no_export]] on its own line before setScale
        shape = next(c for c in parsed_module.classes if c.name == "Shape")
        setScale = next(m for m in shape.methods if m.name == "setScale")
        assert any("mygame::no_export" in a for a in setScale.attributes)

    def test_annotate_attr_children_are_unwrapped(self, tmp_path):
        """ANNOTATE_ATTR children contribute their payload; empty ones are skipped."""
        f = tmp_path / "annotate.hpp"
        f.write_text("void f();\n")
        _SOURCE_CACHE.pop(str(f), None)

        empty = MagicMock()
        empty.kind = CursorKind.ANNOTATE_ATTR
        empty.spelling = ""

        annotate = MagicMock()
        annotate.kind = CursorKind.ANNOTATE_ATTR
        annotate.spelling = "tsujikiri::skip"

        other = MagicMock()
        other.kind = CursorKind.PARM_DECL

        cursor = MagicMock()
        cursor.location.file.name = str(f)
        cursor.extent.start.line = 1
        cursor.extent.start.column = 1
        cursor.extent.end.line = 1
        cursor.extent.end.column = 1
        cursor.get_children.return_value = [other, empty, annotate]

        assert _get_attributes(cursor) == ["tsujikiri::skip"]


# ---------------------------------------------------------------------------
# [[clang::annotate(...)]] attribute extraction (annotations.hpp)
# ---------------------------------------------------------------------------


class TestClangAnnotateAttributes:
    """``[[clang::annotate("<spec>")]]`` is an alias for ``[[<spec>]]``."""

    def _hidden(self, annotations_module):
        return next(c for c in annotations_module.classes if c.name == "Hidden")

    def test_class_annotate_is_detected_mid_line(self, annotations_module):
        # Placed as ``class [[clang::annotate(...)]] Hidden`` — the text scanner
        # cannot see that position, so this exercises the cursor path.
        assert self._hidden(annotations_module).attributes == ["tsujikiri::skip"]

    def test_constructor_annotate_detected(self, annotations_module):
        ctor = self._hidden(annotations_module).constructors[0]
        assert "tsujikiri::skip" in ctor.attributes

    def test_method_annotate_with_argument(self, annotations_module):
        area = next(m for m in self._hidden(annotations_module).methods if m.name == "area")
        assert area.attributes == ['tsujikiri::rename("Alias")']

    def test_field_annotate_detected(self, annotations_module):
        radius = next(f for f in self._hidden(annotations_module).fields if f.name == "radius_")
        assert radius.attributes == ["tsujikiri::readonly"]

    def test_custom_namespace_payload(self, annotations_module):
        method = next(m for m in self._hidden(annotations_module).methods if m.name == "internalUpdate")
        assert method.attributes == ["mygame::no_export"]

    def test_bare_payload_kept_verbatim(self, annotations_module):
        # Qualification happens in AttributeProcessor, not the parser.
        method = next(m for m in self._hidden(annotations_module).methods if m.name == "bareSkip")
        assert method.attributes == ["skip"]

    def test_enum_value_annotate_detected(self, annotations_module):
        color = next(e for e in annotations_module.enums if e.name == "Color")
        red = next(v for v in color.values if v.name == "Red")
        assert red.attributes == ["tsujikiri::skip"]

    def test_free_function_annotate_detected(self, annotations_module):
        fn = next(f for f in annotations_module.functions if f.name == "freeHelper")
        assert fn.attributes == ['tsujikiri::doc("Free helper")']

    def test_raw_annotate_form_never_leaks(self, annotations_module):
        """No node keeps the wrapped ``clang::annotate(...)`` spelling."""
        hidden = self._hidden(annotations_module)
        for method in hidden.methods:
            assert not any(a.startswith("clang::annotate") for a in method.attributes)
        for ctor in hidden.constructors:
            assert not any(a.startswith("clang::annotate") for a in ctor.attributes)
        for field in hidden.fields:
            assert not any(a.startswith("clang::annotate") for a in field.attributes)
        for fn in annotations_module.functions:
            assert not any(a.startswith("clang::annotate") for a in fn.attributes)
        for enum in annotations_module.enums:
            assert not any(a.startswith("clang::annotate") for a in enum.attributes)


# ---------------------------------------------------------------------------
# Default parameter value extraction (defaults.hpp)
# ---------------------------------------------------------------------------


class TestGetDefaultValue:
    def test_no_tokens_returns_none(self):
        cursor = MagicMock()
        cursor.get_tokens.return_value = []
        assert _get_default_value(cursor) is None

    def test_no_equals_returns_none(self):
        cursor = MagicMock()
        tok = MagicMock()
        tok.spelling = "x"
        cursor.get_tokens.return_value = [tok]
        assert _get_default_value(cursor) is None

    def test_equals_with_no_following_token_returns_none(self):
        cursor = MagicMock()
        eq = MagicMock()
        eq.spelling = "="
        cursor.get_tokens.return_value = [eq]
        assert _get_default_value(cursor) is None


class TestDefaultParameterValues:
    def _cls(self, defaults_parsed_module):
        return next(c for c in defaults_parsed_module.classes if c.name == "Defaults")

    def test_integer_default_on_compute(self, defaults_parsed_module):
        cls = self._cls(defaults_parsed_module)
        compute = next(m for m in cls.methods if m.name == "compute")
        x = next(p for p in compute.parameters if p.name == "x")
        assert x.default_value == "0"

    def test_second_integer_default_on_compute(self, defaults_parsed_module):
        cls = self._cls(defaults_parsed_module)
        compute = next(m for m in cls.methods if m.name == "compute")
        y = next(p for p in compute.parameters if p.name == "y")
        assert y.default_value == "1"

    def test_float_default_on_scale(self, defaults_parsed_module):
        cls = self._cls(defaults_parsed_module)
        scale = next(m for m in cls.methods if m.name == "scale")
        factor = next(p for p in scale.parameters if p.name == "factor")
        assert factor.default_value == "1.0"

    def test_bool_default_on_scale(self, defaults_parsed_module):
        cls = self._cls(defaults_parsed_module)
        scale = next(m for m in cls.methods if m.name == "scale")
        normalize = next(p for p in scale.parameters if p.name == "normalize")
        assert normalize.default_value == "true"

    def test_no_default_returns_none(self, defaults_parsed_module):
        cls = self._cls(defaults_parsed_module)
        no_default = next(m for m in cls.methods if m.name == "noDefault")
        for p in no_default.parameters:
            assert p.default_value is None

    def test_free_function_defaults(self, defaults_parsed_module):
        fn = next(f for f in defaults_parsed_module.functions if f.name == "freeWithDefault")
        x = next(p for p in fn.parameters if p.name == "x")
        assert x.default_value == "42"
        flag = next(p for p in fn.parameters if p.name == "flag")
        assert flag.default_value == "false"


# ---------------------------------------------------------------------------
# Branch coverage: _parse_enum skips non-ENUM_CONSTANT_DECL children (183->182)
# ---------------------------------------------------------------------------


class TestParseEnumSkipsNonConstant:
    def test_non_enum_constant_child_is_ignored(self):
        """If a cursor child has a kind other than ENUM_CONSTANT_DECL it must be skipped."""
        cursor = MagicMock()
        cursor.spelling = "TestEnum"
        cursor.location.file = None  # _get_attributes returns [] for None file

        non_const_child = MagicMock()
        non_const_child.kind = CursorKind.UNEXPOSED_DECL

        good_child = MagicMock()
        good_child.kind = CursorKind.ENUM_CONSTANT_DECL
        good_child.spelling = "ValueA"
        good_child.enum_value = 0
        good_child.location.file = None

        cursor.get_children.return_value = [non_const_child, good_child]

        result = _parse_enum(cursor, "ns")
        assert len(result.values) == 1
        assert result.values[0].name == "ValueA"


# ---------------------------------------------------------------------------
# Branch coverage: namespace not in filter is skipped (302->299)
# ---------------------------------------------------------------------------


class TestNamespaceNotInFilter:
    def test_unmatched_namespace_excluded(self, tmp_path: Path) -> None:
        """Parsing a file with two namespaces while filtering for only one must
        exclude entities from the other namespace, exercising the False branch
        of ``if not namespaces or entry.spelling in namespaces``."""
        hpp = tmp_path / "multi_ns.hpp"
        hpp.write_text(
            "namespace wanted { int foo(); }\nnamespace unwanted { int bar(); }\n",
            encoding="utf-8",
        )
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17"])
        module = parse_translation_unit(src, ["wanted"], "multi_ns_test")
        fn_names = {f.name for f in module.functions}
        assert "foo" in fn_names
        assert "bar" not in fn_names


# ---------------------------------------------------------------------------
# Branch coverage: explicit -x flag not duplicated (319->322)
# ---------------------------------------------------------------------------


class TestExplicitXArgNotDuplicated:
    def test_parse_with_explicit_x_cpp(self, tmp_path: Path) -> None:
        """When parse_args already contains ``-x``, it must not be prepended again."""
        hpp = tmp_path / "xarg.hpp"
        hpp.write_text("namespace ns { int foo(); }\n", encoding="utf-8")
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17", "-x", "c++"])
        module = parse_translation_unit(src, ["ns"], "xarg_test")
        assert module is not None
        assert any(f.name == "foo" for f in module.functions)


# ---------------------------------------------------------------------------
# Branch coverage: bundled libcxx injection (715-719)
# ---------------------------------------------------------------------------


class TestBundledLibcxx:
    def test_bundled_dirs_absent_skips_block(self, tmp_path: Path) -> None:
        """Branch 715->721: bundled dirs do not exist — entire block skipped."""
        hpp = tmp_path / "no_bundled.hpp"
        hpp.write_text("namespace ns { int foo(); }\n", encoding="utf-8")
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17"])
        with patch.object(Path, "is_dir", return_value=False):
            module = parse_translation_unit(src, ["ns"], "no_bundled")
        assert module is not None

    def test_bundled_dirs_present_nostdinc_already_in_args(self, tmp_path: Path) -> None:
        """Branch 716->718: bundled dirs exist, -nostdinc++ already in args — not appended again."""
        hpp = tmp_path / "nostdinc.hpp"
        hpp.write_text("namespace ns { int foo(); }\n", encoding="utf-8")
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17", "-nostdinc++"])
        with patch.object(Path, "is_dir", return_value=True):
            module = parse_translation_unit(src, ["ns"], "nostdinc_preset")
        assert module is not None

    def test_bundled_dirs_present_libcxx_already_in_args(self, tmp_path: Path) -> None:
        """Branch 718->721: bundled dirs exist, libcxx already in args — isystem not appended again."""
        hpp = tmp_path / "libcxx.hpp"
        hpp.write_text("namespace ns { int foo(); }\n", encoding="utf-8")
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17", "-isystem/usr/local/libcxx"])
        with patch.object(Path, "is_dir", return_value=True):
            module = parse_translation_unit(src, ["ns"], "libcxx_preset")
        assert module is not None

    def test_symlinked_clang_package_resolves_to_real_bundled_dirs(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A symlinked clang package file (Bazel runfiles) must yield the canonical bundled include dirs."""
        real_native = Path(clang.__file__).resolve().parent / "native"
        if not (real_native / "libcxx").is_dir():
            pytest.skip("libclang wheel does not bundle libcxx")
        runfiles_pkg = tmp_path / "runfiles" / "clang"
        runfiles_pkg.mkdir(parents=True)
        link = runfiles_pkg / "__init__.py"
        try:
            link.symlink_to(Path(clang.__file__).resolve())
        except OSError:
            pytest.skip("symlinks are not available")
        hpp = tmp_path / "symlinked.hpp"
        hpp.write_text("#include <cstdint>\nnamespace ns { std::int64_t foo(); }\n", encoding="utf-8")
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17"])
        with patch.object(clang, "__file__", str(link)):
            module = parse_translation_unit(src, ["ns"], "symlinked", verbose=True)
        args_line = next(line for line in capsys.readouterr().err.splitlines() if line.startswith("[parse]"))
        assert repr(f"-isystem{real_native / 'libcxx'}") in args_line
        assert repr(f"-isystem{real_native / 'resource' / 'include'}") in args_line
        assert "runfiles" not in args_line.split("args=", 1)[1]
        assert module.functions[0].return_type == "std::int64_t"


# ---------------------------------------------------------------------------
# Branch coverage: Darwin sysroot injection (735-743)
# ---------------------------------------------------------------------------


class TestGetSdkPath:
    """_get_sdk_path is called directly, so these cover it on every platform.

    Going through parse_translation_unit would only reach this code on macOS,
    leaving it uncovered on the Linux and Windows CI legs.
    """

    def test_returns_stripped_sdk_path(self) -> None:
        with patch("tsujikiri.parser.subprocess.check_output", return_value="/some/sdk\n") as mock_xcrun:
            assert _get_sdk_path() == "/some/sdk"
        mock_xcrun.assert_called_once()

    def test_empty_output_returns_empty_string(self) -> None:
        with patch("tsujikiri.parser.subprocess.check_output", return_value="  \n"):
            assert _get_sdk_path() == ""

    def test_subprocess_error_returns_none(self) -> None:
        with patch(
            "tsujikiri.parser.subprocess.check_output",
            side_effect=_subprocess.SubprocessError("xcrun failed"),
        ):
            assert _get_sdk_path() is None

    def test_file_not_found_returns_none(self) -> None:
        with patch(
            "tsujikiri.parser.subprocess.check_output",
            side_effect=FileNotFoundError("xcrun not found"),
        ):
            assert _get_sdk_path() is None

    def test_result_is_memoised_across_calls(self) -> None:
        """The whole point of the cache: xcrun runs once, not once per source."""
        with patch("tsujikiri.parser.subprocess.check_output", return_value="/sdk\n") as mock_xcrun:
            assert _get_sdk_path() == "/sdk"
            assert _get_sdk_path() == "/sdk"
            assert _get_sdk_path() == "/sdk"
        mock_xcrun.assert_called_once()

    def test_reset_caches_clears_the_memo(self) -> None:
        with patch("tsujikiri.parser.subprocess.check_output", return_value="/first\n"):
            assert _get_sdk_path() == "/first"
        _reset_caches()
        with patch("tsujikiri.parser.subprocess.check_output", return_value="/second\n"):
            assert _get_sdk_path() == "/second"


class TestDarwinSysroot:
    """The -isysroot call site.

    platform.system is patched in every test so the Darwin branch is exercised
    on Linux and Windows too; without it these assertions pass vacuously off macOS.
    """

    @staticmethod
    def _darwin():
        return patch("tsujikiri.parser.platform.system", return_value="Darwin")

    def test_isysroot_already_in_args_skips_xcrun(self, tmp_path: Path) -> None:
        """-isysroot already present — xcrun is not consulted."""
        hpp = tmp_path / "sysroot.hpp"
        hpp.write_text("namespace ns { int foo(); }\n", encoding="utf-8")
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17", "-isysroot", "/some/sdk"])
        with self._darwin(), patch("tsujikiri.parser.subprocess.check_output") as mock_xcrun:
            module = parse_translation_unit(src, ["ns"], "isysroot_preset")
        mock_xcrun.assert_not_called()
        assert module is not None

    def test_sdk_path_is_appended(self, tmp_path: Path, capsys) -> None:
        """A non-empty SDK path is passed to clang as -isysroot."""
        hpp = tmp_path / "sysroot0.hpp"
        hpp.write_text("namespace ns { int foo(); }\n", encoding="utf-8")
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17"])
        with self._darwin(), patch("tsujikiri.parser.subprocess.check_output", return_value="/fake/sdk\n"):
            module = parse_translation_unit(src, ["ns"], "sdk_added", verbose=True)
        assert module is not None
        err = capsys.readouterr().err
        assert "-isysroot" in err
        assert "/fake/sdk" in err

    def test_empty_sdk_path_not_added(self, tmp_path: Path, capsys) -> None:
        """xcrun returns an empty string — -isysroot is not appended."""
        hpp = tmp_path / "sysroot2.hpp"
        hpp.write_text("namespace ns { int foo(); }\n", encoding="utf-8")
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17"])
        with self._darwin(), patch("tsujikiri.parser.subprocess.check_output", return_value="  \n"):
            module = parse_translation_unit(src, ["ns"], "empty_sdk", verbose=True)
        assert module is not None
        assert "-isysroot" not in capsys.readouterr().err

    def test_xcrun_subprocess_error_silenced(self, tmp_path: Path) -> None:
        """SubprocessError from xcrun is caught and parsing continues."""
        hpp = tmp_path / "sysroot3.hpp"
        hpp.write_text("namespace ns { int foo(); }\n", encoding="utf-8")
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17"])
        with (
            self._darwin(),
            patch(
                "tsujikiri.parser.subprocess.check_output",
                side_effect=_subprocess.SubprocessError("xcrun failed"),
            ),
        ):
            module = parse_translation_unit(src, ["ns"], "xcrun_error")
        assert module is not None

    def test_xcrun_file_not_found_silenced(self, tmp_path: Path) -> None:
        """FileNotFoundError (xcrun not installed) is caught and parsing continues."""
        hpp = tmp_path / "sysroot4.hpp"
        hpp.write_text("namespace ns { int foo(); }\n", encoding="utf-8")
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17"])
        with (
            self._darwin(),
            patch(
                "tsujikiri.parser.subprocess.check_output",
                side_effect=FileNotFoundError("xcrun not found"),
            ),
        ):
            module = parse_translation_unit(src, ["ns"], "xcrun_missing")
        assert module is not None

    def test_non_darwin_never_calls_xcrun(self, tmp_path: Path) -> None:
        """The other side of the platform branch, covered on macOS too."""
        hpp = tmp_path / "sysroot5.hpp"
        hpp.write_text("namespace ns { int foo(); }\n", encoding="utf-8")
        src = SourceConfig(path=str(hpp), parse_args=["-std=c++17"])
        with (
            patch("tsujikiri.parser.platform.system", return_value="Linux"),
            patch("tsujikiri.parser.subprocess.check_output") as mock_xcrun,
        ):
            module = parse_translation_unit(src, ["ns"], "linux_no_xcrun")
        mock_xcrun.assert_not_called()
        assert module is not None


# ---------------------------------------------------------------------------
# _type_from_tokens — comprehensive real-libclang tests
#
# Many std:: types are misreported by libclang (typically as 'int') when they
# appear in constructor parameters whose constructor has a member-initialiser
# list.  _type_from_tokens works around this by reconstructing the type from
# the source token stream.
#
# Tests are grouped into:
#   • Primitive / built-in            — not affected by the bug
#   • Pointer / reference             — not affected
#   • std::string variants            — AFFECTED (bug produces 'int')
#   • std::string_view variants       — not affected
#   • Template containers / wrappers  — AFFECTED (bug produces 'int')
#   • std::function / shared_ptr      — not affected
#   • Multi-parameter function        — mixed
#   • Widget constructors (regression)— AFFECTED (the original bug trigger)
#
# Integration path: parse_translation_unit → _parse_parameters →
#   _type_from_tokens → IRParameter.type_spelling
# ---------------------------------------------------------------------------


class TestTypeFromTokens:
    """Verify _type_from_tokens yields correct type spellings via the full IR pipeline.

    The fixture `type_tokens_module` parses type_tokens.hpp which is designed to
    exercise every interesting case including those that trigger the libclang bug.
    """

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _fn_types(mod, name: str) -> list[str]:
        fn = next(f for f in mod.functions if f.name == name)
        return [p.type_spelling for p in fn.parameters]

    @staticmethod
    def _ctor_types(mod, class_name: str, n_params: int) -> list[str]:
        cls = next(c for c in mod.classes if c.name == class_name)
        ctor = next(c for c in cls.constructors if len(c.parameters) == n_params)
        return [p.type_spelling for p in ctor.parameters]

    # ------------------------------------------------------------------
    # Primitive / built-in — libclang reports these correctly
    # ------------------------------------------------------------------

    def test_int(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_int") == ["int"]

    def test_double(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_double") == ["double"]

    def test_bool(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_bool") == ["bool"]

    def test_unsigned_int(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_unsigned_int") == ["unsigned int"]

    def test_long_long(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_long_long") == ["long long"]

    def test_size_t(self, type_tokens_module: object) -> None:
        # std::size_t spans tokens ['std', '::', 'size_t', name]; :: is normalised
        assert self._fn_types(type_tokens_module, "f_size_t") == ["std::size_t"]

    # ------------------------------------------------------------------
    # Pointer / reference — not affected by the bug
    # ------------------------------------------------------------------

    def test_int_ptr(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_int_ptr") == ["int *"]

    def test_const_char_ptr(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_const_char_ptr") == ["const char *"]

    def test_int_ref(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_int_ref") == ["int &"]

    def test_const_int_ref(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_const_int_ref") == ["const int &"]

    # ------------------------------------------------------------------
    # std::string — affected by the libclang bug (would return 'int' without fix)
    # ------------------------------------------------------------------

    def test_string_value(self, type_tokens_module: object) -> None:
        # libclang cursor.type.spelling would say 'int'; tokens give 'std::string'
        assert self._fn_types(type_tokens_module, "f_string") == ["std::string"]

    def test_string_ref(self, type_tokens_module: object) -> None:
        # tokens: ['std', '::', 'string', '&', name] → 'std::string &'
        assert self._fn_types(type_tokens_module, "f_string_ref") == ["std::string &"]

    def test_string_cref(self, type_tokens_module: object) -> None:
        # tokens: ['const', 'std', '::', 'string', '&', name] → 'const std::string &'
        assert self._fn_types(type_tokens_module, "f_string_cref") == ["const std::string &"]

    def test_string_rref(self, type_tokens_module: object) -> None:
        # tokens: ['std', '::', 'string', '&&', name] → 'std::string &&'
        assert self._fn_types(type_tokens_module, "f_string_rref") == ["std::string &&"]

    # ------------------------------------------------------------------
    # std::string_view — NOT affected by the bug; token path still correct
    # ------------------------------------------------------------------

    def test_string_view_value(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_sv") == ["std::string_view"]

    def test_string_view_cref(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_sv_cref") == ["const std::string_view &"]

    # ------------------------------------------------------------------
    # std::vector — affected by the bug ('int' without fix).
    # Template bracket tokens are normalized to canonical spacing.
    # ------------------------------------------------------------------

    def test_vec_int(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_vec_int") == ["std::vector<int>"]

    def test_vec_string(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_vec_string") == ["std::vector<std::string>"]

    def test_vec_int_cref(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_vec_int_cref") == ["const std::vector<int> &"]

    # ------------------------------------------------------------------
    # std::map — affected by the bug
    # ------------------------------------------------------------------

    def test_map_string_int(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_map_string_int") == ["std::map<std::string, int>"]

    # ------------------------------------------------------------------
    # std::optional — affected by the bug
    # ------------------------------------------------------------------

    def test_optional_string(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_opt_string") == ["std::optional<std::string>"]

    # ------------------------------------------------------------------
    # Nested templates — affected by the bug.
    # Note: '>>' is a single token in C++11+ (closes two templates).
    # ------------------------------------------------------------------

    def test_nested_vector_pair(self, type_tokens_module: object) -> None:
        # tokens end with '>>' (single token).
        assert self._fn_types(type_tokens_module, "f_nested") == ["std::vector<std::pair<int, std::string>>"]

    # ------------------------------------------------------------------
    # std::function — NOT affected by the bug; token path still exercised
    # ------------------------------------------------------------------

    def test_function_void_int(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_fn_void_int") == ["std::function<void (int)>"]

    def test_function_int_two_doubles(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_fn_int_two_doubles") == ["std::function<int (double, double)>"]

    # ------------------------------------------------------------------
    # std::shared_ptr — NOT affected by the bug
    # ------------------------------------------------------------------

    def test_shared_ptr_obj(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "f_shared_obj") == ["std::shared_ptr<Obj>"]

    # ------------------------------------------------------------------
    # Multi-parameter function — verifies each positional slot is correct
    # ------------------------------------------------------------------

    def test_multi_param_string(self, type_tokens_module: object) -> None:
        types = self._fn_types(type_tokens_module, "f_multi")
        assert types[0] == "std::string"

    def test_multi_param_int(self, type_tokens_module: object) -> None:
        types = self._fn_types(type_tokens_module, "f_multi")
        assert types[1] == "int"

    def test_multi_param_vec_double_cref(self, type_tokens_module: object) -> None:
        types = self._fn_types(type_tokens_module, "f_multi")
        assert types[2] == "const std::vector<double> &"

    # ------------------------------------------------------------------
    # Widget constructors — regression for the original bug trigger.
    #
    # Widget(std::string name, std::vector<int> ids) uses std::move in its
    # initialiser list. Without _type_from_tokens, libclang reports both
    # parameter types as 'int'.  With the fix, both are correctly extracted
    # from the source token stream.
    # ------------------------------------------------------------------

    def test_widget_ctor_std_move_string_param(self, type_tokens_module: object) -> None:
        """std::string in a constructor with a std::move initialiser list."""
        types = self._ctor_types(type_tokens_module, "Widget", 2)
        assert types[0] == "std::string"

    def test_widget_ctor_std_move_vector_param(self, type_tokens_module: object) -> None:
        """std::vector<int> in a constructor with a std::move initialiser list."""
        types = self._ctor_types(type_tokens_module, "Widget", 2)
        assert types[1] == "std::vector<int>"

    def test_widget_ctor_cref_string_param(self, type_tokens_module: object) -> None:
        """const std::string & in a second constructor (also has initialiser list)."""
        types = self._ctor_types(type_tokens_module, "Widget", 3)
        assert types[0] == "const std::string &"

    def test_widget_ctor_map_param(self, type_tokens_module: object) -> None:
        """std::map<std::string, int> in a constructor — heavily templated arg."""
        types = self._ctor_types(type_tokens_module, "Widget", 3)
        assert types[1] == "std::map<std::string, int>"

    def test_widget_ctor_optional_param(self, type_tokens_module: object) -> None:
        """std::optional<double> in a constructor."""
        types = self._ctor_types(type_tokens_module, "Widget", 3)
        assert types[2] == "std::optional<double>"

    # ------------------------------------------------------------------
    # Direct _type_from_tokens unit tests on raw libclang cursors.
    # These bypass the IR pipeline and call the function directly to verify
    # its behaviour on actual token sequences reported by libclang.
    # ------------------------------------------------------------------

    def test_direct_string_in_init_list_ctor(self, tmp_path: Path) -> None:
        """_type_from_tokens returns 'std::string' even when cursor.type.spelling says 'int'."""
        hpp = tmp_path / "direct_test.hpp"
        hpp.write_text(
            "#include <string>\n"
            "#include <vector>\n"
            "namespace dt {\n"
            "class Foo {\n"
            "public:\n"
            "    std::string s_;\n"
            "    std::vector<int> v_;\n"
            "    Foo(std::string s, std::vector<int> v) : s_(std::move(s)), v_(std::move(v)) {}\n"
            "};\n"
            "}\n",
            encoding="utf-8",
        )
        args = ["-x", "c++", "-std=c++17"]

        index = ci.Index.create()
        tu = index.parse(str(hpp), args=args)

        parm_cursors: list[object] = []
        hpp_path = str(hpp)

        def _collect(cursor: object) -> None:
            loc = cursor.location
            if (
                cursor.kind == CursorKind.CONSTRUCTOR
                and cursor.access_specifier == AccessSpecifier.PUBLIC
                and loc.file is not None
                and loc.file.name == hpp_path
            ):
                parm_cursors.extend(c for c in cursor.get_children() if c.kind == CursorKind.PARM_DECL)
            for child in cursor.get_children():
                _collect(child)

        _collect(tu.cursor)

        assert len(parm_cursors) == 2, f"expected 2 PARM_DECLs, got {len(parm_cursors)}"
        s_cursor, v_cursor = parm_cursors

        # Document whether the libclang bug is present on this platform/version.
        # Some libclang builds correctly report the type even in init-list ctors;
        # the token workaround is safe either way and must always return the right type.
        _ = s_cursor.type.spelling  # may be 'int' (bug) or 'std::string' (fixed)

        # _type_from_tokens must return the correct type regardless
        assert _type_from_tokens(s_cursor) == "std::string"
        assert _type_from_tokens(v_cursor) == "std::vector<int>"

    def test_direct_no_name_falls_back_to_cursor_type(self, tmp_path: Path) -> None:
        """Unnamed parameters (no spelling) fall back to cursor.type.spelling."""
        hpp = tmp_path / "unnamed.hpp"
        hpp.write_text(
            "namespace un { void f(int, double); }\n",
            encoding="utf-8",
        )
        args = ["-x", "c++", "-std=c++17"]

        index = ci.Index.create()
        tu = index.parse(str(hpp), args=args)

        parm_cursors: list[object] = []

        def _collect(cursor: object) -> None:
            if cursor.kind == CursorKind.FUNCTION_DECL and cursor.spelling == "f":
                parm_cursors.extend(c for c in cursor.get_children() if c.kind == CursorKind.PARM_DECL)
            for child in cursor.get_children():
                _collect(child)

        _collect(tu.cursor)
        assert len(parm_cursors) == 2

        # Unnamed parameters have empty spelling; function falls back to cursor.type.spelling
        for p in parm_cursors:
            assert p.spelling == "", f"expected unnamed param, got {p.spelling!r}"
            result = _type_from_tokens(p)
            assert result == p.type.spelling


# ---------------------------------------------------------------------------
# Branch coverage: _type_from_tokens lines 73 and 76 (mock-based)
# ---------------------------------------------------------------------------


class TestTypeFromTokensBranches:
    """Cover the two remaining branches of _type_from_tokens using mocks."""

    def test_name_is_first_token_returns_cursor_type(self) -> None:
        """When the parameter name is the very first token (i == 0), return cursor.type.spelling.

        This safety guard fires when the type and name spellings are identical,
        e.g. ``void f(Foo Foo)``.  Without the guard the type extraction would
        produce an empty string.
        """
        cursor = MagicMock()
        cursor.spelling = "Foo"
        tok = MagicMock()
        tok.spelling = "Foo"
        cursor.get_tokens.return_value = [tok]
        cursor.type.spelling = "Foo"
        assert _type_from_tokens(cursor) == "Foo"

    def test_name_absent_from_tokens_falls_back_to_cursor_type(self) -> None:
        """When cursor.spelling is not found in any token, return cursor.type.spelling.

        This happens with macro-expanded parameter names: get_tokens() returns
        the unexpanded macro identifier while cursor.spelling returns the
        expanded name, so the name is never matched.
        """
        cursor = MagicMock()
        cursor.spelling = "myvar"
        tok_int = MagicMock()
        tok_int.spelling = "int"
        tok_macro = MagicMock()
        tok_macro.spelling = "MYNAME"
        cursor.get_tokens.return_value = [tok_int, tok_macro]
        cursor.type.spelling = "int"
        assert _type_from_tokens(cursor) == "int"


# ---------------------------------------------------------------------------
# _type_from_tokens — namespace and global-qualifier cases (type_tokens.hpp)
#
# All functions below live in ``namespace types`` in type_tokens.hpp, which
# includes type_namespaces.hpp for the outer::inner user types.
#
# Groups:
#   • Global-namespace-qualified std:: types  (::std::...)
#   • Nested-namespace user types             (outer::inner::Type)
#   • Cross-namespace combinations
# ---------------------------------------------------------------------------


class TestTypeFromTokensNamespaces:
    """Verify _type_from_tokens for global-qualifier and nested-namespace types."""

    @staticmethod
    def _fn_types(mod: object, name: str) -> list[str]:
        fn = next(f for f in mod.functions if f.name == name)
        return [p.type_spelling for p in fn.parameters]

    # ------------------------------------------------------------------
    # Global-namespace-qualified std:: types (::std::...)
    # The leading '::' token is kept as a global qualifier while namespace
    # separators are normalized without whitespace.
    # ------------------------------------------------------------------

    def test_g_string(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "g_string") == ["::std::string"]

    def test_g_string_cref(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "g_string_cref") == ["const ::std::string &"]

    def test_g_string_rref(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "g_string_rref") == ["::std::string &&"]

    def test_g_vec_int(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "g_vec_int") == ["::std::vector<int>"]

    def test_g_optional_string(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "g_optional_string") == ["::std::optional<::std::string>"]

    def test_g_map_string_int(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "g_map_string_int") == ["::std::map<::std::string, int>"]

    def test_g_function_void_string(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "g_function_void_string") == ["::std::function<void (::std::string)>"]

    # ------------------------------------------------------------------
    # Nested-namespace user types (outer::inner::Type)
    # libclang reports these correctly; the token path still exercises
    # the :: normalisation across multiple namespace separators.
    # ------------------------------------------------------------------

    def test_n_nested_value(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "n_nested_value") == ["outer::inner::Nested"]

    def test_n_nested_cref(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "n_nested_cref") == ["const outer::inner::Nested &"]

    def test_n_nested_ptr(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "n_nested_ptr") == ["outer::inner::Nested *"]

    def test_n_mid_unnamed_falls_back_to_cursor_type(self, type_tokens_module: object) -> None:
        # Unnamed parameter (no spelling) → falls back to cursor.type.spelling
        assert self._fn_types(type_tokens_module, "n_mid_value") == ["outer::Mid"]

    def test_n_global_nested(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "n_global_nested") == ["::outer::inner::Nested"]

    def test_n_global_deep_ptr(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "n_global_deep_ptr") == ["::outer::inner::Deep *"]

    # ------------------------------------------------------------------
    # Cross-namespace: std containers holding user types and mixed args
    # ------------------------------------------------------------------

    def test_m_multi_first_param(self, type_tokens_module: object) -> None:
        types = self._fn_types(type_tokens_module, "m_multi")
        assert types[0] == "outer::inner::Nested"

    def test_m_multi_second_param(self, type_tokens_module: object) -> None:
        types = self._fn_types(type_tokens_module, "m_multi")
        assert types[1] == "::std::string"

    def test_m_vec_nested(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "m_vec_nested") == ["::std::vector<outer::inner::Nested>"]

    def test_m_map_nested_string(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "m_map_nested_string") == [
            "::std::map<outer::inner::Nested, ::std::string>"
        ]

    def test_m_function_nested_unnamed(self, type_tokens_module: object) -> None:
        assert self._fn_types(type_tokens_module, "m_function_nested") == [
            "::std::function<outer::inner::Nested (::std::string, outer::Mid)>"
        ]


# ---------------------------------------------------------------------------
# _canonicalize_operator
# ---------------------------------------------------------------------------


class TestCanonicalizeOperator:
    def test_binary_minus_unchanged(self) -> None:
        assert _canonicalize_operator("operator-", 1) == "operator-"

    def test_unary_minus(self) -> None:
        assert _canonicalize_operator("operator-", 0) == "operator-unary"

    def test_unary_plus(self) -> None:
        assert _canonicalize_operator("operator+", 0) == "operator+unary"

    def test_binary_plus_unchanged(self) -> None:
        assert _canonicalize_operator("operator+", 1) == "operator+"

    def test_prefix_increment(self) -> None:
        assert _canonicalize_operator("operator++", 0) == "operator++prefix"

    def test_postfix_increment(self) -> None:
        assert _canonicalize_operator("operator++", 1) == "operator++postfix"

    def test_prefix_decrement(self) -> None:
        assert _canonicalize_operator("operator--", 0) == "operator--prefix"

    def test_postfix_decrement(self) -> None:
        assert _canonicalize_operator("operator--", 1) == "operator--postfix"

    # A free operator carries its left-hand operand as an extra leading parameter,
    # so the same spellings shift by one relative to the member convention.
    def test_free_unary_minus(self) -> None:
        assert _canonicalize_operator("operator-", 1, is_member=False) == "operator-unary"

    def test_free_binary_minus_unchanged(self) -> None:
        assert _canonicalize_operator("operator-", 2, is_member=False) == "operator-"

    def test_free_unary_plus(self) -> None:
        assert _canonicalize_operator("operator+", 1, is_member=False) == "operator+unary"

    def test_free_binary_plus_unchanged(self) -> None:
        assert _canonicalize_operator("operator+", 2, is_member=False) == "operator+"

    def test_free_prefix_increment(self) -> None:
        assert _canonicalize_operator("operator++", 1, is_member=False) == "operator++prefix"

    def test_free_postfix_increment(self) -> None:
        assert _canonicalize_operator("operator++", 2, is_member=False) == "operator++postfix"

    def test_free_prefix_decrement(self) -> None:
        assert _canonicalize_operator("operator--", 1, is_member=False) == "operator--prefix"

    def test_free_postfix_decrement(self) -> None:
        assert _canonicalize_operator("operator--", 2, is_member=False) == "operator--postfix"

    def test_free_zero_params_clamps_to_unary(self) -> None:
        """A malformed zero-parameter free operator must not produce a negative arity."""
        assert _canonicalize_operator("operator-", 0, is_member=False) == "operator-unary"

    def test_other_operator_passthrough(self) -> None:
        assert _canonicalize_operator("operator==", 1) == "operator=="
        assert _canonicalize_operator("operator<<", 1) == "operator<<"
        assert _canonicalize_operator("operator[]", 1) == "operator[]"


# ---------------------------------------------------------------------------
# Unit tests for _param_types_from_fn_tokens (parser.py lines 90-136)
# ---------------------------------------------------------------------------


def _tok(spelling: str) -> MagicMock:
    t: MagicMock = MagicMock()
    t.spelling = spelling
    return t


def _cursor_with_tokens(name: str, spellings: list[str]) -> MagicMock:
    c: MagicMock = MagicMock()
    c.spelling = name
    c.get_tokens.return_value = [_tok(s) for s in spellings]
    return c


class TestParamTypesFromFnTokens:
    def test_two_primitive_params(self) -> None:
        c = _cursor_with_tokens("foo", ["foo", "(", "int", ",", "float", ")"])
        assert _param_types_from_fn_tokens(c) == ["int", "float"]

    def test_no_params(self) -> None:
        c = _cursor_with_tokens("foo", ["foo", "(", ")"])
        assert _param_types_from_fn_tokens(c) == []

    def test_name_not_in_tokens(self) -> None:
        c = _cursor_with_tokens("foo", ["bar", "(", "int", ")"])
        assert _param_types_from_fn_tokens(c) == []

    def test_name_not_followed_by_paren(self) -> None:
        c = _cursor_with_tokens("foo", ["foo", "int", "foo", "(", "float", ")"])
        assert _param_types_from_fn_tokens(c) == ["float"]

    def test_name_is_last_token(self) -> None:
        c = _cursor_with_tokens("foo", ["foo"])
        assert _param_types_from_fn_tokens(c) == []

    def test_template_comma_not_split(self) -> None:
        c = _cursor_with_tokens(
            "foo",
            ["foo", "(", "std", "::", "map", "<", "int", ",", "float", ">", ")"],
        )
        assert _param_types_from_fn_tokens(c) == ["std::map<int, float>"]

    def test_nested_parens_tracked(self) -> None:
        c = _cursor_with_tokens(
            "foo",
            ["foo", "(", "std", "::", "function", "<", "void", "(", "int", ")", ">", ")"],
        )
        assert _param_types_from_fn_tokens(c) == ["std::function<void (int)>"]

    def test_consecutive_commas_skip_empty(self) -> None:
        c = _cursor_with_tokens("foo", ["foo", "(", "int", ",", ",", "float", ")"])
        assert _param_types_from_fn_tokens(c) == ["int", "float"]

    def test_namespace_separator_normalized(self) -> None:
        c = _cursor_with_tokens("foo", ["foo", "(", "std", "::", "string", ")"])
        assert _param_types_from_fn_tokens(c) == ["std::string"]

    def test_unclosed_param_list_returns_empty(self) -> None:
        # No closing ) → for loop exhausts → return []  (branch 106->136)
        c = _cursor_with_tokens("foo", ["foo", "(", "int"])
        assert _param_types_from_fn_tokens(c) == []

    def test_whitespace_only_token_normalized_empty(self) -> None:
        # Token with pure whitespace spelling: normalized collapses to "" → not appended  (branch 122->124)
        c = _cursor_with_tokens("foo", ["foo", "(", " ", ")"])
        assert _param_types_from_fn_tokens(c) == []


# ---------------------------------------------------------------------------
# Unit test for _parse_parameters fallback path (parser.py line 158)
# ---------------------------------------------------------------------------


class TestParseParametersFallback:
    def test_unnamed_zero_extent_param_uses_fallback_type(self) -> None:
        mock_arg: MagicMock = MagicMock()
        mock_arg.kind = ci.CursorKind.PARM_DECL
        mock_arg.spelling = ""
        mock_arg.get_tokens.return_value = []

        mock_cursor: MagicMock = MagicMock()
        mock_cursor.spelling = "myFunc"
        mock_cursor.get_children.return_value = [mock_arg]
        mock_cursor.get_tokens.return_value = [_tok("myFunc"), _tok("("), _tok("int"), _tok(")")]

        params = _parse_parameters(mock_cursor)
        assert len(params) == 1
        assert params[0].type_spelling == "int"
        assert params[0].name == ""


# ---------------------------------------------------------------------------
# Unit tests for _get_deprecation_message edge cases (parser.py lines 208, 211)
# ---------------------------------------------------------------------------


class TestGetDeprecationMessageEdgeCases:
    def test_no_file_returns_none(self) -> None:
        """cursor.location.file is None → returns None immediately (line 208)."""
        tok = MagicMock()
        tok.spelling = "deprecated"

        location = MagicMock()
        location.file = None

        cursor = MagicMock()
        cursor.get_tokens.return_value = [tok]
        cursor.location = location

        assert _get_deprecation_message(cursor) is None

    def test_empty_file_returns_none(self) -> None:
        """_read_source_lines returns [] → returns None immediately (line 211)."""
        import os
        import tempfile

        tok = MagicMock()
        tok.spelling = "deprecated"

        with tempfile.NamedTemporaryFile(suffix=".hpp", delete=False) as f:
            temp_path = f.name  # empty file

        try:
            _SOURCE_CACHE.pop(temp_path, None)

            location_file = MagicMock()
            location_file.name = temp_path

            location = MagicMock()
            location.file = location_file

            cursor = MagicMock()
            cursor.get_tokens.return_value = [tok]
            cursor.location = location

            assert _get_deprecation_message(cursor) is None
        finally:
            os.unlink(temp_path)


# ---------------------------------------------------------------------------
# Unit test for _is_scoped_enum with leading non-"enum" token (line 263->262)
# ---------------------------------------------------------------------------


class TestIsScopedEnumLeadingToken:
    def test_typedef_enum_not_scoped(self) -> None:
        """Tokens start with 'typedef' before 'enum' — exercises 263->262 False branch."""
        tok_typedef = MagicMock()
        tok_typedef.spelling = "typedef"
        tok_enum = MagicMock()
        tok_enum.spelling = "enum"
        tok_name = MagicMock()
        tok_name.spelling = "OldStyle"

        cursor = MagicMock()
        cursor.get_tokens.return_value = [tok_typedef, tok_enum, tok_name]

        assert _is_scoped_enum(cursor) is False

    def test_typedef_enum_class_is_scoped(self) -> None:
        """Tokens 'typedef enum class' — leading 'typedef' False branch then 'class' True."""
        tok_typedef = MagicMock()
        tok_typedef.spelling = "typedef"
        tok_enum = MagicMock()
        tok_enum.spelling = "enum"
        tok_class = MagicMock()
        tok_class.spelling = "class"
        tok_name = MagicMock()
        tok_name.spelling = "Scoped"

        cursor = MagicMock()
        cursor.get_tokens.return_value = [tok_typedef, tok_enum, tok_class, tok_name]

        assert _is_scoped_enum(cursor) is True


# ---------------------------------------------------------------------------
# Unit test for _parse_class USING_DECLARATION with no TYPE_REF child (487->491)
# ---------------------------------------------------------------------------


class TestParseClassUsingDeclNoTypeRef:
    def test_using_decl_no_type_ref_child(self) -> None:
        """USING_DECLARATION child has no TYPE_REF child → loop exhausts (487->491 branch)."""
        # Mock USING_DECLARATION cursor with empty children (no TYPE_REF)
        using_decl = MagicMock()
        using_decl.kind = CursorKind.USING_DECLARATION
        using_decl.access_specifier = AccessSpecifier.PUBLIC
        using_decl.spelling = "process"
        using_decl.get_children.return_value = []  # empty → loop exhausts → 487->491

        # Mock class cursor — location.file = None avoids file I/O in _get_attributes
        class_cursor = MagicMock()
        class_cursor.spelling = "MockClass"
        class_cursor.kind = CursorKind.STRUCT_DECL
        class_cursor.location.file = None
        class_cursor.get_children.return_value = [using_decl]
        class_cursor.availability = MagicMock()  # != AvailabilityKind.DEPRECATED → not deprecated

        ir_cls = _parse_class(class_cursor, "ns")

        assert len(ir_cls.using_declarations) == 1
        assert ir_cls.using_declarations[0].member_name == "process"


# ---------------------------------------------------------------------------
# parse_translation_unit_ir — the pre-upgrade seam used by the parse cache
# ---------------------------------------------------------------------------


class TestParseTranslationUnitIrSeam:
    """parse_translation_unit must stay exactly upgrade_module(parse_..._ir(...))."""

    @staticmethod
    def _source() -> SourceConfig:
        return SourceConfig(
            path=str(Path(__file__).parent / "nested_namespaces.hpp"),
            parse_args=["-std=c++20"],
        )

    def test_returns_a_plain_ir_module(self) -> None:
        module = parse_translation_unit_ir(self._source(), ["outer::inner"], "seam")
        assert type(module) is IRModule
        assert not isinstance(module, TIRModule)

    def test_ir_classes_are_plain_ir_classes(self) -> None:
        module = parse_translation_unit_ir(self._source(), ["outer::inner"], "seam")
        assert [c.name for c in module.classes] == ["Deep"]
        assert type(module.classes[0]) is IRClass

    def test_wrapper_equals_manual_upgrade(self) -> None:
        namespaces = ["outer::inner"]
        wrapped = parse_translation_unit(self._source(), namespaces, "seam")
        manual = upgrade_module(parse_translation_unit_ir(self._source(), namespaces, "seam"))
        assert isinstance(wrapped, TIRModule)
        assert wrapped.name == manual.name
        assert wrapped.namespaces == manual.namespaces
        assert [c.name for c in wrapped.classes] == [c.name for c in manual.classes]
        assert [c.qualified_name for c in wrapped.classes] == [c.qualified_name for c in manual.classes]
        assert [e.name for e in wrapped.enums] == [e.name for e in manual.enums]
        assert [f.name for f in wrapped.functions] == [f.name for f in manual.functions]

    def test_class_by_name_identity_is_preserved(self) -> None:
        module = parse_translation_unit_ir(self._source(), ["outer::inner"], "seam")
        assert module.classes[0] is module.class_by_name["Deep"]

    def test_missing_source_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            parse_translation_unit_ir(SourceConfig(path=str(tmp_path / "nope.hpp")), [], "seam")

    def test_clang_errors_are_collected(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.hpp"
        bad.write_text('#error "seam test error"\n', encoding="utf-8")
        errors: list[str] = []
        parse_translation_unit_ir(SourceConfig(path=str(bad)), [], "seam", clang_errors=errors)
        assert any("seam test error" in e for e in errors)


# ---------------------------------------------------------------------------
# _is_inline_namespace — C API binding and its token-scan fallback
# ---------------------------------------------------------------------------


class TestBindCursorPredicate:
    def test_missing_symbol_returns_none(self) -> None:
        """An older libclang without the symbol must fall back, not raise."""
        assert _bind_cursor_predicate(object(), "clang_NoSuchSymbol_xyz") is None

    def test_present_symbol_is_bound(self) -> None:
        fn = _bind_cursor_predicate(ci.conf.lib, "clang_Cursor_isInlineNamespace")
        assert fn is not None
        assert fn.restype is ctypes.c_uint


class TestIsInlineNamespaceFallback:
    """The token-scan branch runs on any clang whose libclang lacks the symbol."""

    @staticmethod
    def _namespace(name: str):
        fixture = Path(__file__).parent / "nested_namespaces.hpp"
        tu = ci.Index.create().parse(str(fixture), args=["-x", "c++", "-std=c++20"])
        outer = next(c for c in tu.cursor.get_children() if c.spelling == "outer")
        return next(c for c in outer.get_children() if c.spelling == name)

    def test_fallback_detects_inline_namespace(self, monkeypatch) -> None:
        monkeypatch.setattr("tsujikiri.parser._CLANG_IS_INLINE_NAMESPACE", None)
        assert _is_inline_namespace(self._namespace("v2")) is True

    def test_fallback_rejects_plain_namespace(self, monkeypatch) -> None:
        monkeypatch.setattr("tsujikiri.parser._CLANG_IS_INLINE_NAMESPACE", None)
        assert _is_inline_namespace(self._namespace("inner")) is False

    def test_fallback_handles_an_empty_token_stream(self, monkeypatch) -> None:
        monkeypatch.setattr("tsujikiri.parser._CLANG_IS_INLINE_NAMESPACE", None)
        cursor = MagicMock()
        cursor.get_tokens.return_value = iter([])
        assert _is_inline_namespace(cursor) is False

    def test_c_api_and_fallback_agree_on_the_fixture(self, monkeypatch) -> None:
        """Both paths must classify hand-written `inline namespace` identically."""
        for name, expected in (("v2", True), ("inner", False)):
            assert _is_inline_namespace(self._namespace(name)) is expected
            monkeypatch.setattr("tsujikiri.parser._CLANG_IS_INLINE_NAMESPACE", None)
            assert _is_inline_namespace(self._namespace(name)) is expected
            monkeypatch.undo()
