import { Tabs } from 'expo-router/js-tabs'
import { Platform, Text } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import { useEspacio } from '../../context/EspacioContext'

/** Oculta el ítem del tab bar sin marcar la ruta como unreachable (SDK 58: href:null redirige al tab inicial). */
const ocultarEnTabBar = {
  tabBarButton: () => null,
  tabBarItemStyle: { display: 'none' as const },
}

export default function TabsLayout() {
  const insets = useSafeAreaInsets()
  const tabBarBottom = Math.max(insets.bottom, Platform.OS === 'android' ? 12 : 8)
  const { mostrarModulosFamiliares } = useEspacio()

  return (
    <Tabs
      screenOptions={{
        tabBarActiveTintColor:   '#c8f060',
        tabBarInactiveTintColor: '#a9a9a4',
        tabBarStyle: {
          position: 'absolute',
          left: 12,
          right: 12,
          bottom: tabBarBottom,
          borderTopColor: '#202020',
          borderTopWidth: 1,
          backgroundColor: '#0f0f0f',
          height: 66,
          borderRadius: 16,
          paddingTop: 8,
          paddingBottom: 8,
        },
        sceneStyle: { paddingBottom: 98 + tabBarBottom },
        tabBarLabelStyle: {
          fontSize: 13,
          fontWeight: '600',
        },
        headerShown: false,
      }}
    >
      <Tabs.Screen
        name="index"
        options={{
          title: 'Dashboard',
          tabBarIcon: ({ color }) => <Text style={{ color, fontSize: 20 }}>◈</Text>,
        }}
      />
      <Tabs.Screen
        name="gastos"
        options={{
          title: 'Gastos comunes',
          href: mostrarModulosFamiliares ? '/(tabs)/gastos' : null,
          tabBarIcon: ({ color }) => <Text style={{ color, fontSize: 20 }}>⊕</Text>,
        }}
      />
      <Tabs.Screen
        name="liquidacion"
        options={{
          title: 'Resumen común',
          href: mostrarModulosFamiliares ? '/(tabs)/liquidacion' : null,
          tabBarIcon: ({ color }) => <Text style={{ color, fontSize: 20 }}>⇄</Text>,
        }}
      />
      {/* Rutas alcanzables desde el menú lateral; no usan href:null (roto en SDK 58). */}
      <Tabs.Screen name="sueldos"           options={{ title: 'Sueldos', ...ocultarEnTabBar }} />
      <Tabs.Screen name="presupuesto"       options={{ title: 'Presupuesto', ...ocultarEnTabBar }} />
      <Tabs.Screen name="tarjetas/index"    options={{ title: 'Tarjetas', ...ocultarEnTabBar }} />
      <Tabs.Screen name="tarjeta-pagar"     options={{ title: 'Pagar tarjeta', ...ocultarEnTabBar }} />
      <Tabs.Screen name="nuevo-movimiento"  options={{ title: 'Nuevo movimiento', ...ocultarEnTabBar }} />
      <Tabs.Screen name="perfil"            options={{ title: 'Perfil', ...ocultarEnTabBar }} />
      <Tabs.Screen name="categorias"        options={{ title: 'Categorías', ...ocultarEnTabBar }} />
      <Tabs.Screen name="pendientes"        options={{ title: 'Pendientes', ...ocultarEnTabBar }} />
      <Tabs.Screen name="asistente"         options={{ title: 'Asistente', ...ocultarEnTabBar }} />
      <Tabs.Screen name="cuenta/[id]"       options={{ title: 'Cuenta', ...ocultarEnTabBar }} />
      <Tabs.Screen name="inversiones/index" options={{ title: 'Inversiones', ...ocultarEnTabBar }} />
      <Tabs.Screen name="inversiones/[id]"  options={{ title: 'Inversión', ...ocultarEnTabBar }} />
    </Tabs>
  )
}
