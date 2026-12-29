"""Package semantics, topology metadata, refusal boundaries and saved-file checks."""
import copy
import hashlib
from pathlib import Path
import subprocess
import sys
import zipfile
import xml.etree.ElementTree as ET

import pytest

from object_healer import three_mf as t


VERTICES = [[0., 0., 0.], [1., 0., 0.], [0., 1., 0.], [0., 0., 1.]]
TRIANGLES = [[0, 2, 1], [0, 1, 3], [1, 2, 3], [2, 0, 3]]
MODEL_OPEN = (f'<model xmlns="{t.CORE}" xmlns:p="{t.PRODUCTION}" '
              'xmlns:custom="urn:example:topology" requiredextensions="p" unit="inch">')
TYPES = (f'<Types xmlns="{t.CONTENT_TYPES}"><Default Extension="rels" '
         'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
         '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>').encode()


def mesh_xml(*, broken=False, triangle_attrs="", object_attrs="", extra="", prefix=""):
    q = prefix + ":" if prefix else ""
    namespace = f' xmlns:{prefix}="{t.CORE}"' if prefix else ""
    vertices = "".join(f'<{q}vertex x="{v[0]}" y="{v[1]}" z="{v[2]}"/>' for v in VERTICES)
    triangles = "".join(f'<{q}triangle v1="{a}" v2="{b}" v3="{c}" {triangle_attrs}/>'
                        for a, b, c in TRIANGLES[:3 if broken else 4])
    return (f'<object id="3" type="model" name="kept" {object_attrs}>'
            f'<{q}mesh{namespace}><{q}vertices>{vertices}</{q}vertices>'
            f'<{q}triangles>{triangles}</{q}triangles></{q}mesh>{extra}</object>')


def entries(*, broken=False, triangle_attrs="", object_attrs="", extra="", prefix=""):
    main = (MODEL_OPEN + '<metadata name="designer">Aaron &amp; team</metadata>'
            '<resources><object id="1" type="model" p:UUID="kept-uuid">'
            '<components><component objectid="3" p:path="/3D/Objects/child.model" '
            'transform="1 0 0 0 1 0 0 0 1 10 20 30"/></components></object>'
            '<basematerials id="9"><base name="red" displaycolor="#FF0000"/></basematerials>'
            '</resources><build><item objectid="1" transform="2 0 0 0 2 0 0 0 2 1 2 3"/>'
            '</build></model>').encode()
    child = (MODEL_OPEN.replace('unit="inch"', 'unit="millimeter"') +
             '<!-- namespace prefixes and comments survive -->' + '<resources>' +
             mesh_xml(broken=broken, triangle_attrs=triangle_attrs, object_attrs=object_attrs,
                      extra=extra, prefix=prefix) + '</resources></model>').encode()
    return {"[Content_Types].xml": TYPES,
            "_rels/.rels": (f'<Relationships xmlns="{t.REL}"><Relationship Id="r1" '
                            f'Type="{t.MODEL_REL}" Target="/3D/3dmodel.model"/></Relationships>').encode(),
            "3D/3dmodel.model": main,
            "3D/_rels/3dmodel.model.rels": (f'<Relationships xmlns="{t.REL}">'
                f'<Relationship Id="r1" Type="{t.MODEL_REL}" Target="Objects/child.model"/></Relationships>').encode(),
            "3D/Objects/child.model": child,
            "Metadata/project_settings.config": b'{"seam_position":"back","support_enable":true}',
            "Metadata/model_settings.config": b'<config><object id="1"><metadata key="extruder" value="2"/></object></config>',
            "Metadata/thumbnail.png": b'\x89PNG\r\n\x1a\nkept',
            "custom.bin": b'opaque\x00payload'}


def archive(path, members=None):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as package:
        package.comment = b"retained archive comment"
        for name, data in (entries() if members is None else members).items():
            package.writestr(name, data)
    return path


def fixed(payload, label):
    payload["triangles"] = copy.deepcopy(TRIANGLES)
    return payload


def test_gui_imports_without_optional_numpy():
    subprocess.run([sys.executable, "-c",
                    "import sys; sys.modules['numpy'] = None; from object_healer import gui"], check=True)


def test_reprojection_without_numpy_preserves_destination(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "numpy", None)
    monkeypatch.delitem(sys.modules, "object_healer.paint_transfer", raising=False)
    painted = archive(tmp_path / "painted.3mf", entries(broken=True, triangle_attrs='paint_color="4"'))
    dest = tmp_path / "healed.3mf"
    dest.write_bytes(b"existing output")
    with pytest.raises(t.Refused, match="requires NumPy.*'manifold' extra"):
        t.repair(painted, dest, fixed, reproject_paint=True)
    assert dest.read_bytes() == b"existing output"


def test_repairs_resource_preserves_units_transforms_materials_and_unrelated_bytes(tmp_path):
    members = entries(broken=True)
    source = archive(tmp_path / "source.3mf", members)
    before = source.read_bytes()
    destination = tmp_path / "healed.3mf"
    calls = []

    def callback(payload, label):
        calls.append((copy.deepcopy(payload), label))
        return fixed(payload, label)

    summary = t.repair(source, destination, callback)
    assert source.read_bytes() == before
    assert (summary.mesh_count, summary.changed_meshes, summary.vertices, summary.faces) == (1, 1, 4, 4)
    assert summary.units == ("millimeter",)
    assert summary.preserved_entries == len(members) - 1
    saved = t.Package(destination)
    assert calls[0][1] == "3D/Objects/child.model, object 3"
    assert saved.models["3D/3dmodel.model"].unit == "inch"
    assert saved.meshes[0].unit == "millimeter"
    assert saved.meshes[0].triangles == TRIANGLES
    for path, data in members.items():
        if path != "3D/Objects/child.model":
            assert saved.entries[path] == data
    assert b'<!-- namespace prefixes and comments survive -->' in saved.entries["3D/Objects/child.model"]
    assert b'requiredextensions="p"' in saved.entries["3D/Objects/child.model"]
    with zipfile.ZipFile(destination) as z:
        assert z.comment == b"retained archive comment"


@pytest.mark.parametrize("attrs", ['paint_color="12"', 'paint_supports="1"', 'paint_seam="2"',
                                  'pid="9" p1="0" p2="0" p3="0"', 'custom:face="8"'])
def test_unchanged_painted_and_material_geometry_is_byte_preserved(tmp_path, attrs):
    source = archive(tmp_path / "source.3mf", entries(triangle_attrs=attrs))
    destination = tmp_path / "healed.3mf"
    summary = t.repair(source, destination, lambda payload,label: payload)
    assert summary.changed_meshes == 0
    assert summary.preserved_entries == len(entries())
    assert t.Package(destination).entries == t.Package(source).entries


@pytest.mark.parametrize("attrs", ['paint_color="12"', 'paint_supports="1"', 'paint_seam="2"',
                                  'pid="9" p1="0" p2="0" p3="0"'])
def test_topology_changing_repair_refuses_paint_and_materials_without_overwriting(tmp_path, attrs):
    source = archive(tmp_path / "source.3mf", entries(broken=True, triangle_attrs=attrs))
    before = source.read_bytes()
    destination = tmp_path / "existing.3mf"
    destination.write_bytes(b"previous result stays")
    with pytest.raises(t.Refused, match="invalidate per-triangle"):
        t.repair(source, destination, fixed)
    assert destination.read_bytes() == b"previous result stays"
    assert source.read_bytes() == before
    assert not list(tmp_path.glob(".object-healer-*"))


@pytest.mark.parametrize("attrs,extra", [
    ('custom:index="1"', ''), ('', '<custom:indices>0 1 2</custom:indices>'),
    ('', '<metadata name="slic3r:seam_points">0,1</metadata>')])
def test_object_level_unknown_topology_annotations_refuse_changed_geometry(tmp_path, attrs, extra):
    source = archive(tmp_path / "source.3mf", entries(broken=True, object_attrs=attrs, extra=extra))
    with pytest.raises(t.Refused, match="invalidate per-triangle"):
        t.repair(source, tmp_path / "out.3mf", fixed)


def test_uniform_object_material_and_production_uuid_survive_changed_geometry(tmp_path):
    source = archive(tmp_path / "source.3mf", entries(broken=True, object_attrs='pid="9" pindex="0" p:UUID="kept"'))
    t.repair(source, tmp_path / "out.3mf", fixed)
    obj = t.Package(tmp_path / "out.3mf").models['3D/Objects/child.model'].objects['3']
    assert obj.get("pid") == "9" and obj.get("pindex") == "0"
    assert obj.get(f"{{{t.PRODUCTION}}}UUID") == "kept"


def test_prefixed_core_geometry_remains_in_correct_namespace(tmp_path):
    source = archive(tmp_path / "source.3mf", entries(broken=True, prefix="c"))
    t.repair(source, tmp_path / "out.3mf", fixed)
    saved = t.Package(tmp_path / "out.3mf")
    assert saved.meshes[0].triangles == TRIANGLES
    assert b'<c:triangle ' in saved.entries['3D/Objects/child.model']


def test_multiple_mesh_resources_are_repaired_independently(tmp_path):
    members = entries(broken=True)
    second = mesh_xml().replace('id="3"','id="4"',1).encode()
    members['3D/Objects/child.model'] = members['3D/Objects/child.model'].replace(b'</resources>',second+b'</resources>')
    members['3D/3dmodel.model'] = members['3D/3dmodel.model'].replace(
        b'</components>',b'<component objectid="4" p:path="/3D/Objects/child.model" transform="1 0 0 0 1 0 0 0 1 40 50 60"/></components>')
    source = archive(tmp_path/'multi.3mf',members)
    labels=[]
    def callback(payload,label):
        labels.append(label)
        return fixed(payload,label)
    summary=t.repair(source,tmp_path/'out.3mf',callback)
    assert (summary.mesh_count,summary.changed_meshes,summary.vertices,summary.faces) == (2,1,8,8)
    assert labels == ['3D/Objects/child.model, object 3','3D/Objects/child.model, object 4']
    saved=t.Package(tmp_path/'out.3mf')
    assert saved.entries['3D/3dmodel.model'] == members['3D/3dmodel.model']
    assert len(saved.meshes) == 2 and all(mesh.triangles == TRIANGLES for mesh in saved.meshes)


@pytest.mark.parametrize("name,content", [
    ('Metadata/model_settings.config', b'<config><object><volume firstid="0" lastid="2"/></object></config>'),
    ('Metadata/model_settings.config', b'<config><object><text_info text="hi"/></object></config>'),
    ('Metadata/cut_information.xml', b'<objects><object><cut_id connectors_cnt="2"/></object></objects>'),
    ('Metadata/plate_1.gcode', b'G28\nG1 X1')])
def test_topology_sidecars_or_cached_toolpaths_refuse_changed_geometry(tmp_path, name, content):
    members = entries(broken=True)
    members[name] = content
    source = archive(tmp_path / "source.3mf", members)
    with pytest.raises(t.Refused, match="invalidate"):
        t.repair(source, tmp_path / "out.3mf", fixed)


def test_stale_slicer_geometry_diagnostics_removed_while_settings_survive(tmp_path):
    members = entries(broken=True)
    members['Metadata/model_settings.config'] = (b'<config><object id="1"><metadata face_count="3"/>'
        b'<part id="3"><mesh_stat face_count="3" edges_fixed="0"/>'
        b'<metadata key="extruder" value="2"/></part></object></config>')
    source = archive(tmp_path / "source.3mf", members)
    t.repair(source, tmp_path / "out.3mf", fixed)
    config = ET.fromstring(t.Package(tmp_path / "out.3mf").entries['Metadata/model_settings.config'])
    assert not config.findall('.//mesh_stat') and not config.findall('.//metadata[@face_count]')
    assert config.find('.//metadata[@key="extruder"]').get('value') == '2'


@pytest.mark.parametrize("name", ['../outside', '/absolute', 'folder/../escape', 'C:/drive', 'bad\\name', 'a//b'])
def test_unsafe_member_names_refused_without_extraction(tmp_path, name):
    members = entries()
    members[name] = b"no extraction"
    with pytest.raises(t.Refused, match="unsafe ZIP"):
        t.Package(archive(tmp_path / 'bad.3mf', members))


@pytest.mark.parametrize("target", ['../../outside.model', 'file:///etc/hosts', 'https://example.com/model',
                                   '%2e%2e/%2e%2e/outside', '/../../outside', '/bad%00.model'])
def test_unsafe_package_references_refused(tmp_path, target):
    members = entries()
    members['3D/_rels/3dmodel.model.rels'] = members['3D/_rels/3dmodel.model.rels'].replace(b'Objects/child.model',target.encode())
    with pytest.raises(t.Refused):
        t.Package(archive(tmp_path / 'bad.3mf', members))


def test_external_relationships_refused(tmp_path):
    members = entries()
    members['_rels/.rels'] = members['_rels/.rels'].replace(b'Id="r1"',b'Id="r1" TargetMode="External"')
    with pytest.raises(t.Refused, match="external package relationships"):
        t.Package(archive(tmp_path / 'bad.3mf',members))


def test_duplicate_and_symlink_entries_refused(tmp_path):
    source = archive(tmp_path / 'bad.3mf')
    with zipfile.ZipFile(source,'a') as z:
        with pytest.warns(UserWarning):
            z.writestr('custom.bin',b'duplicate')
    with pytest.raises(t.Refused, match="duplicate"):
        t.Package(source)
    source = archive(tmp_path / 'symlink.3mf')
    with zipfile.ZipFile(source,'a') as z:
        info = zipfile.ZipInfo('link')
        info.create_system = 3
        info.external_attr = 0o120777 << 16
        z.writestr(info,'/etc/hosts')
    with pytest.raises(t.Refused, match="symlink"):
        t.Package(source)


def test_archive_size_limits_checked_before_callback(tmp_path, monkeypatch):
    source = archive(tmp_path / 'source.3mf')
    monkeypatch.setattr(t,'MAX_MEMBER_BYTES',10)
    with pytest.raises(t.Refused, match="size limit"):
        t.repair(source,tmp_path / 'out.3mf',lambda *_: pytest.fail('callback ran'))


@pytest.mark.parametrize("path", ['3D/3dmodel.model', '[Content_Types].xml', '_rels/.rels'])
def test_dtd_entities_refused_in_every_parsed_part(tmp_path,path):
    members = entries()
    members[path] = b'<!DOCTYPE model [<!ENTITY expanded "bad">]>' + members[path]
    with pytest.raises(t.Refused, match="DTDs and entities"):
        t.Package(archive(tmp_path / 'bad.3mf',members))


def test_unsupported_required_extension_refused(tmp_path):
    members = entries()
    members['3D/Objects/child.model'] = members['3D/Objects/child.model'].replace(b'requiredextensions="p"',b'requiredextensions="custom"')
    with pytest.raises(t.Refused, match="unsupported required"):
        t.Package(archive(tmp_path / 'bad.3mf',members))


def test_missing_and_cyclic_components_refused(tmp_path):
    members = entries()
    members['3D/3dmodel.model'] = members['3D/3dmodel.model'].replace(b'objectid="3"',b'objectid="99"')
    with pytest.raises(t.Refused,match="missing component"):
        t.Package(archive(tmp_path / 'missing.3mf',members))
    members = entries()
    members['3D/3dmodel.model'] = members['3D/3dmodel.model'].replace(b'objectid="3" p:path="/3D/Objects/child.model"',b'objectid="1"')
    with pytest.raises(t.Refused,match="component cycle"):
        t.Package(archive(tmp_path / 'cycle.3mf',members))


@pytest.mark.parametrize("bad", [
    {"vertices": VERTICES,"triangles":TRIANGLES[:3]},
    {"vertices": VERTICES,"triangles": [face[::-1] for face in TRIANGLES]},
    {"vertices": VERTICES,"triangles":TRIANGLES + [TRIANGLES[0]]},
    {"vertices": VERTICES,"triangles":[[99,1,2]]},
    {"vertices": [[float('nan'),0,0]] + VERTICES[1:],"triangles":TRIANGLES},
    {"vertices": VERTICES,"triangles":[[True,1,2]]}])
def test_invalid_callback_geometry_never_replaces_destination(tmp_path,bad):
    source = archive(tmp_path / 'source.3mf')
    destination = tmp_path / 'existing.3mf'
    destination.write_bytes(b'old')
    with pytest.raises(t.Refused):
        t.repair(source,destination,lambda *_:copy.deepcopy(bad))
    assert destination.read_bytes() == b'old'


def test_callback_failure_preserves_both_files(tmp_path):
    source = archive(tmp_path / 'source.3mf')
    original_hash = hashlib.sha256(source.read_bytes()).digest()
    destination = tmp_path / 'existing.3mf'
    destination.write_bytes(b'old')
    def fail(*_):
        raise RuntimeError('repair failed')
    with pytest.raises(RuntimeError,match='repair failed'):
        t.repair(source,destination,fail)
    assert destination.read_bytes() == b'old'
    assert hashlib.sha256(source.read_bytes()).digest() == original_hash


def test_saved_package_is_revalidated_before_atomic_replace(tmp_path, monkeypatch):
    source = archive(tmp_path / 'source.3mf')
    destination = tmp_path / 'existing.3mf'
    destination.write_bytes(b'old')
    original = t.Package
    def package(path, **kwargs):
        result = original(path, **kwargs)
        if Path(path) != source:
            result.entries['custom.bin'] = b'corruption'
        return result
    monkeypatch.setattr(t,'Package',package)
    with pytest.raises(t.Refused,match='saved 3MF package differs'):
        t.repair(source,destination,lambda payload,label:payload)
    assert destination.read_bytes() == b'old'
    assert not list(tmp_path.glob('.object-healer-*'))


def test_self_overwrite_refused(tmp_path):
    source = archive(tmp_path / 'source.3mf')
    with pytest.raises(t.Refused,match='overwrite the input'):
        t.repair(source,source,lambda *_:pytest.fail('callback ran'))


def test_cavity_shell_accepts_correct_negative_inner_winding():
    inside = [[0.1 + value*0.1 for value in vertex] for vertex in VERTICES]
    cavity = [[index+4 for index in face[::-1]] for face in TRIANGLES]
    t.validate_geometry({'vertices':VERTICES + inside, 'triangles':TRIANGLES + cavity})


def test_hollow_3mf_through_real_blender(blender, tmp_path):
    from object_healer.blender import heal_file
    members = entries()
    inside = [[0.1 + value*0.1 for value in vertex] for vertex in VERTICES]
    cavity = [[index+4 for index in face[::-1]] for face in TRIANGLES]
    mesh = mesh_xml()
    vertices = ''.join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x,y,z in VERTICES + inside)
    triangles = ''.join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a,b,c in TRIANGLES + cavity)
    mesh = '<object id="3" type="model"><mesh><vertices>' + vertices + '</vertices><triangles>' + triangles + '</triangles></mesh></object>'
    members['3D/Objects/child.model'] = (MODEL_OPEN + '<resources>' + mesh + '</resources></model>').encode()
    source = archive(tmp_path / 'hollow.3mf',members)
    result = heal_file(source,tmp_path / 'out.3mf',blender=blender)
    assert result.ok, result.reason
    assert t.Package(source).entries == t.Package(tmp_path / 'out.3mf').entries


def painted_repair(payload, label):
    result = fixed(payload,label)
    result['_triangle_provenance'] = {'schema':1, 'source_triangle_count':3,
        'triangle_sources':[0,1,2,None], 'triangle_corner_sources':[[0,1,2]]*3+[None],
        'vertex_sources':[[0],[1],[2],[3]], 'removed_source_faces':[],
        'repair_tolerance':3**0.5*0.000002,'max_vertex_displacement':0.0}
    return result


@pytest.mark.parametrize('color',['4','8','0C'])
def test_provenance_preserves_uniform_paint_and_unanimous_new_hole_color(tmp_path,color):
    source=archive(tmp_path/'paint.3mf',entries(broken=True,triangle_attrs=f'paint_color="{color}"'))
    summary=t.repair(source,tmp_path/'out.3mf',painted_repair,triangle_provenance=True)
    saved=t.Package(tmp_path/'out.3mf')
    attrs=[tri.get('paint_color') for tri in saved.meshes[0].element.find(f'{{{t.CORE}}}triangles')]
    assert attrs == [color]*4
    assert '1 new hole triangles in 1 patch' in summary.notes[0]


def test_new_hole_with_mixed_boundary_colors_refuses_without_overwriting(tmp_path):
    members=entries(broken=True,triangle_attrs='paint_color="8"')
    members['3D/Objects/child.model']=members['3D/Objects/child.model'].replace(b'paint_color="8"',b'paint_color="0C"',1)
    source=archive(tmp_path/'paint.3mf',members)
    destination=tmp_path/'out.3mf';destination.write_bytes(b'previous')
    with pytest.raises(t.Refused,match='ambiguous neighboring colors'):
        t.repair(source,destination,painted_repair,triangle_provenance=True)
    assert destination.read_bytes()==b'previous'


@pytest.mark.parametrize('attrs',['paint_color="04443"','paint_color="8" paint_supports="1"','pid="9" p1="0"'])
def test_unsupported_subdivision_or_other_triangle_data_refuses_even_with_provenance(tmp_path,attrs):
    source=archive(tmp_path/'paint.3mf',entries(broken=True,triangle_attrs=attrs))
    with pytest.raises(t.Refused,match='paint subdivision, supports, seams'):
        t.repair(source,tmp_path/'out.3mf',painted_repair,triangle_provenance=True)


def test_paint_mapping_requires_valid_provenance_and_bounded_source_geometry(tmp_path):
    source=archive(tmp_path/'paint.3mf',entries(broken=True,triangle_attrs='paint_color="8"'))
    with pytest.raises(t.Refused,match='validated triangle provenance'):
        t.repair(source,tmp_path/'out.3mf',fixed,triangle_provenance=True)
    def wrong_sources(payload,label):
        result=painted_repair(payload,label)
        result['_triangle_provenance']['vertex_sources'][0]=[1]
        return result
    with pytest.raises(t.Refused,match='source vertex identities'):
        t.repair(source,tmp_path/'out.3mf',wrong_sources,triangle_provenance=True)
    def distant(payload,label):
        result=painted_repair(payload,label)
        result['vertices']=[[x+10,y,z] for x,y,z in result['vertices']]
        return result
    with pytest.raises(t.Refused,match='bounded local repair displacement'):
        t.repair(source,tmp_path/'out.3mf',distant,triangle_provenance=True)
    def inflated_tolerance(payload,label):
        result=painted_repair(payload,label)
        result['_triangle_provenance']['repair_tolerance']=1.0
        return result
    with pytest.raises(t.Refused,match='repair tolerance does not match'):
        t.repair(source,tmp_path/'out.3mf',inflated_tolerance,triangle_provenance=True)


def test_uniform_source_color_can_follow_verified_cyclic_corner_permutation(tmp_path):
    source=archive(tmp_path/'paint.3mf',entries(broken=True,triangle_attrs='paint_color="8"'))
    def rotated(payload,label):
        result=painted_repair(payload,label)
        result['triangles']=[face[1:]+face[:1] for face in result['triangles']]
        result['_triangle_provenance']['triangle_corner_sources']=[[1,2,0]]*3+[None]
        return result
    t.repair(source,tmp_path/'out.3mf',rotated,triangle_provenance=True)
    assert all(face.get('paint_color')=='8' for face in t.Package(tmp_path/'out.3mf').meshes[0].element.find(f'{{{t.CORE}}}triangles'))


def test_conflicting_duplicate_source_paint_must_not_survive(tmp_path):
    members=entries(broken=True,triangle_attrs='paint_color="8"')
    members['3D/Objects/child.model']=members['3D/Objects/child.model'].replace(
        b'</triangles>',b'<triangle v1="0" v2="1" v3="2"/></triangles>')
    source=archive(tmp_path/'paint.3mf',members)
    def duplicate(payload,label):
        result=painted_repair(payload,label)
        result['_triangle_provenance'].update(source_triangle_count=4,removed_source_faces=[3])
        return result
    with pytest.raises(t.Refused,match='conflicting colors'):
        t.repair(source,tmp_path/'out.3mf',duplicate,triangle_provenance=True)


def test_missing_bambu_cached_gcode_reference_is_removed_only_with_explicit_option(tmp_path):
    members=entries()
    members['Metadata/_rels/model_settings.config.rels']=(f'<Relationships xmlns="{t.REL}">'
        '<Relationship Id="cached" Type="http://schemas.bambulab.com/package/2021/gcode" Target="/Metadata/plate_1.gcode"/></Relationships>').encode()
    members['Metadata/model_settings.config']=members['Metadata/model_settings.config'].replace(
        b'</config>',b'<plate><metadata key="gcode_file" value="Metadata/plate_1.gcode"/></plate></config>')
    source=archive(tmp_path/'source.3mf',members)
    before=source.read_bytes()
    with pytest.raises(t.Refused,match='missing package target'):
        t.Package(source)
    summary=t.repair(source,tmp_path/'out.3mf',lambda payload,label:payload,discard_missing_cached_toolpaths=True)
    saved=t.Package(tmp_path/'out.3mf')
    assert 'stale Bambu cached-toolpath reference' in summary.notes[0]
    assert not list(ET.fromstring(saved.entries['Metadata/_rels/model_settings.config.rels']))
    assert not ET.fromstring(saved.entries['Metadata/model_settings.config']).findall('.//metadata[@key="gcode_file"]')
    assert source.read_bytes()==before
    assert summary.preserved_entries == len(members)-2
    bad=entries();bad['3D/_rels/3dmodel.model.rels']=bad['3D/_rels/3dmodel.model.rels'].replace(b'Objects/child.model',b'Objects/gone.model')
    with pytest.raises(t.Refused,match='missing package target'):
        t.Package(archive(tmp_path/'bad.3mf',bad),discard_missing_cached_toolpaths=True)
