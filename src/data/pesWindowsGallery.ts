export interface PesWindowsScreenshot {
  file: string;
  width: number;
  height: number;
  title: { en: string; es: string };
  description: { en: string; es: string };
}

export interface PesWindowsGalleryGroup {
  id: string;
  title: { en: string; es: string };
  screenshots: PesWindowsScreenshot[];
}

export const pesWindowsGallery: PesWindowsGalleryGroup[] = [
  {
    id: "dashboard",
    title: { en: "Dashboard", es: "Dashboard" },
    screenshots: [
      {
        file: "pes-dashboard-1.png", width: 1913, height: 1032,
        title: { en: "Cluster dashboard with compact navigation", es: "Panel del clúster con navegación compacta" },
        description: {
          en: "Cluster overview with node, VM and LXC counts, CPU and RAM gauges, usage history, temperatures and node cards.",
          es: "Resumen del clúster con recuentos de nodos, VM y LXC, indicadores de CPU y RAM, histórico de uso, temperaturas y tarjetas de nodos.",
        },
      },
      {
        file: "pes-dashboard-2.png", width: 1916, height: 1033,
        title: { en: "Cluster dashboard with expanded navigation", es: "Panel del clúster con navegación desplegada" },
        description: {
          en: "The same cluster overview with the side menu expanded to show Dashboard, Infrastructure and other application sections.",
          es: "El resumen del clúster con el menú lateral desplegado, que muestra Dashboard, Infraestructura y otras secciones de la aplicación.",
        },
      },
    ],
  },
  {
    id: "infrastructure",
    title: { en: "Infrastructure", es: "Infraestructura" },
    screenshots: [
      {
        file: "pes-infraestructura-1.png", width: 1915, height: 1029,
        title: { en: "Cluster infrastructure overview", es: "Resumen de la infraestructura del clúster" },
        description: {
          en: "Infrastructure tree beside the cluster status, quorum, node and guest counts, and CPU and RAM capacity.",
          es: "Árbol de infraestructura junto al estado y quórum del clúster, los recuentos de nodos y huéspedes y la capacidad de CPU y RAM.",
        },
      },
      {
        file: "pes-infraestructura-2.png", width: 1916, height: 1026,
        title: { en: "Node summary", es: "Resumen del nodo" },
        description: {
          en: "Node summary with resource usage, performance, temperatures, SMART status, Sidecar health and active tasks.",
          es: "Resumen del nodo con uso de recursos, rendimiento, temperaturas, estado SMART, salud del Sidecar y tareas activas.",
        },
      },
      {
        file: "pes-infraestructura-3.png", width: 1912, height: 1031,
        title: { en: "RAM detail", es: "Detalle de la memoria RAM" },
        description: {
          en: "RAM detail dialog showing current usage, a history graph and memory attributes over the node summary.",
          es: "Ventana de detalle de RAM con uso actual, gráfico histórico y atributos de memoria sobre el resumen del nodo.",
        },
      },
      {
        file: "pes-infraestructura-4.png", width: 1914, height: 1031,
        title: { en: "NVMe disk health", es: "Salud de un disco NVMe" },
        description: {
          en: "Detected disk list with an NVMe health dialog showing model, capacity, temperature, SMART status and attributes.",
          es: "Lista de discos detectados con un detalle de salud NVMe que muestra modelo, capacidad, temperatura, estado SMART y atributos.",
        },
      },
      {
        file: "pes-infraestructura-5.png", width: 1916, height: 1028,
        title: { en: "Node services", es: "Servicios del nodo" },
        description: {
          en: "Node services table with a search field, service states, descriptions and an open sort menu.",
          es: "Tabla de servicios del nodo con búsqueda, estados, descripciones y un menú de ordenación abierto.",
        },
      },
      {
        file: "pes-infraestructura-6.png", width: 1917, height: 1027,
        title: { en: "Hardware temperatures", es: "Temperaturas de hardware" },
        description: {
          en: "Hardware view with thermal sensors, memory, voltages and Sidecar panels, plus a dialog listing five additional temperature readings.",
          es: "Vista de hardware con sensores térmicos, memoria, voltajes y Sidecar, más una ventana con cinco lecturas adicionales de temperatura.",
        },
      },
    ],
  },
];
