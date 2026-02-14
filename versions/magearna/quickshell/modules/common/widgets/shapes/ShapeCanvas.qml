import QtQuick

Item {
    id: root

    // Shape geometry inputs
    property bool polygonIsNormalized: false
    property var roundedPolygon: []
    property color color: "transparent"
    property var animation: null

    // Minimal stub: no drawing, just exposes geometry for other items.
}
