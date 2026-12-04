/// macro_enum.hpp — test fixture: an enum declared through a reflection macro.
///
/// MACRO_ENUM(Name, Type, entries...) declares `enum class Name : Type` and, from
/// the same entry list, the reflection data that goes with it: a traits struct
/// holding a second copy of the list and arrays sized by it, plus free functions
/// with deduced return types.  One invocation therefore yields several
/// declarations that all sit on the invocation's first line.

#pragma once

#include <array>
#include <cstddef>
#include <string_view>
#include <type_traits>

#define MACRO_PP_FE_1(M, a) M(a)
#define MACRO_PP_FE_2(M, a, ...) M(a), MACRO_PP_FE_1(M, __VA_ARGS__)
#define MACRO_PP_FE_3(M, a, ...) M(a), MACRO_PP_FE_2(M, __VA_ARGS__)
#define MACRO_PP_FE_4(M, a, ...) M(a), MACRO_PP_FE_3(M, __VA_ARGS__)
#define MACRO_PP_FE_5(M, a, ...) M(a), MACRO_PP_FE_4(M, __VA_ARGS__)
#define MACRO_PP_FE_6(M, a, ...) M(a), MACRO_PP_FE_5(M, __VA_ARGS__)
#define MACRO_PP_PICK(_1, _2, _3, _4, _5, _6, N, ...) N
#define MACRO_PP_FOR_EACH(M, ...)                                                                                      \
    MACRO_PP_PICK(__VA_ARGS__, MACRO_PP_FE_6, MACRO_PP_FE_5, MACRO_PP_FE_4, MACRO_PP_FE_3, MACRO_PP_FE_2,              \
                  MACRO_PP_FE_1)(M, __VA_ARGS__)

#define MACRO_ENUM_VALUE(ITEM) static_cast<underlying_type>(enum_type::ITEM)
#define MACRO_ENUM_NAME(ITEM) std::string_view(#ITEM)

#define MACRO_REFLECT_ENUM(Enum, ...)                                                                                  \
    struct Enum##_traits                                                                                               \
    {                                                                                                                  \
        using enum_type = Enum;                                                                                        \
        using underlying_type = std::underlying_type_t<Enum>;                                                          \
                                                                                                                       \
        enum internal_enum { __VA_ARGS__ };                                                                            \
                                                                                                                       \
        static constexpr inline auto values = std::array{ MACRO_PP_FOR_EACH(MACRO_ENUM_VALUE, __VA_ARGS__) };          \
                                                                                                                       \
        static constexpr inline auto names = std::array{ MACRO_PP_FOR_EACH(MACRO_ENUM_NAME, __VA_ARGS__) };            \
    };                                                                                                                 \
                                                                                                                       \
    [[maybe_unused]] constexpr auto _macro_enum_size(Enum) noexcept                                                    \
    {                                                                                                                  \
        return Enum##_traits::values.size();                                                                           \
    }                                                                                                                  \
                                                                                                                       \
    [[maybe_unused]] constexpr const auto& _macro_enum_names(Enum) noexcept                                            \
    {                                                                                                                  \
        return Enum##_traits::names;                                                                                   \
    }

#define MACRO_ENUM(Enum, Type, ...)                                                                                    \
    enum class Enum : Type { __VA_ARGS__ };                                                                            \
                                                                                                                       \
    MACRO_REFLECT_ENUM(Enum, __VA_ARGS__)
